%
% SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
%

%% @doc Precompile modules for AtomVM and write down which BEAM opcode every
%% byte of their native code was generated for.
%%
%%     erl -pa HERE -pa JIT_BEAMS -noshell -s census_recorder -s init stop \
%%         -- TARGET BEAMS_DIR TABLES_DIR FILE.beam...
%%
%% HERE holds this module and a jit.beam compiled with census_transform. The
%% precompiled modules are written to BEAMS_DIR, so that the native code can be
%% compared with the code of the archive that is measured: it has to be the
%% same, byte for byte, or the tables do not describe it.
%%
%% TABLES_DIR/MODULE.txt gets one line per region of the native code, in the
%% order of the code. A region extends to the start of the next one. Offsets
%% count from the start of the native code, where the jump table is.
%%
%%     module NAME
%%     table  0
%%     op     OFFSET NAME LEFT  code of one instruction of the module. LEFT is the
%%                              size of the bytecode from there to its end, which is
%%                              the same for every target
%%     cold   OFFSET NAME AT    block at the end of the module that belongs to
%%                              the instruction whose code is at AT
%%     shared OFFSET NAME       block that several instructions call, at the end of
%%                              the module, named after the function of the backend
%%                              that emits it. import_stubs is after the jump table
%%     end    OFFSET            what follows: the table of labels and lines
%%     reuse  OFFSET TARGET     not a region: the compiler asked for a branch, which
%%                              ends at OFFSET, to TARGET, the code it emitted
%%                              for another instruction
%%
%% The name of an instruction is that of its opcode. The opcodes that call a BIF
%% are followed by its name, for example gc_bif2:+, and external calls by :bif
%% if the function called is a BIF in BEAM. The compiler generates some
%% sequences as one: they have the names of all their opcodes, for example
%% is_tuple&test_arity. An instruction without any code of its own has an empty
%% region.
-module(census_recorder).

-export([start/0]).

-export([
    jump_table/3,
    import_stubs/2,
    opcode/3,
    add_label/3,
    add_deferred_stub/3,
    add_deferred_raise/6,
    take_deferred_stubs/2,
    take_deferred_raises/2,
    jump_to_offset/3
]).

start() ->
    [Target, BeamsDir, TablesDir | Files] = init:get_plain_arguments(),
    ?MODULE = ets:new(?MODULE, [named_table, public, ordered_set]),
    lists:foreach(
        fun(File) ->
            ets:delete_all_objects(?MODULE),
            ok = jit_precompile:compile(Target, BeamsDir ++ "/", false, File),
            write(TablesDir, File)
        end,
        Files
    ).

%%-----------------------------------------------------------------------------
%% Called by the transformed jit module
%%-----------------------------------------------------------------------------

note(Event) ->
    true = ets:insert(?MODULE, {ets:info(?MODULE, size), Event}).

jump_table(Backend, State, LabelsCount) ->
    note({jump_table, Backend:offset(State)}),
    Backend:jump_table(State, LabelsCount).

import_stubs(Backend, State) ->
    note({import_stubs, Backend:offset(State)}),
    Backend:import_stubs(State).

opcode(Backend, State, Code) ->
    note({opcode, Backend:offset(State), Code}).

add_label(Backend, State0, Label) ->
    State1 = Backend:add_label(State0, Label),
    note({label, Backend:offset(State1), Label}),
    State1.

add_deferred_stub(Backend, State0, Body) ->
    {State1, Label} = Backend:add_deferred_stub(State0, Body),
    note({deferred, Label}),
    {State1, Label}.

add_deferred_raise(Backend, State, Label, SiteOffset, Primitive, Args) ->
    note({deferred, Label}),
    Backend:add_deferred_raise(State, Label, SiteOffset, Primitive, Args).

take_deferred_stubs(Backend, State0) ->
    {Stubs, State1} = Backend:take_deferred_stubs(State0),
    note({flush, Backend:offset(State0), [{Label, function_name(Body)} || {Label, Body} <- Stubs]}),
    {Stubs, State1}.

take_deferred_raises(Backend, State0) ->
    {Raises, State1} = Backend:take_deferred_raises(State0),
    note({flush, Backend:offset(State0), [{element(1, Raise), "raise"} || Raise <- Raises]}),
    {Raises, State1}.

jump_to_offset(Backend, State0, Target) ->
    State1 = Backend:jump_to_offset(State0, Target),
    note({reuse, Backend:offset(State1), Target}),
    State1.

%% "emit_compare_stub_body" for fun emit_compare_stub_body/1
function_name(Fun) ->
    {name, Name} = erlang:fun_info(Fun, name),
    lists:last([Part || Part <- string:lexemes(atom_to_list(Name), "-./"), Part > "9"]).

%%-----------------------------------------------------------------------------
%% From the events of a module to its table
%%-----------------------------------------------------------------------------

write(TablesDir, File) ->
    Module = filename:basename(File, ".beam"),
    Events = [Event || {_, Event} <- ets:tab2list(?MODULE)],
    [Base] = [Offset || {jump_table, Offset} <- Events],
    Imports = [{"shared", Offset, ["import_stubs"]} || {import_stubs, Offset} <- Events],
    LastAttempt = last_attempt(Events, infinity, []),
    Starts = [size(Code) || {opcode, _, Code} <- LastAttempt],
    {opcode, _, Bytecode} = lists:keyfind(opcode, 1, LastAttempt),
    Names = names(instructions(Bytecode, imports(File)), Starts),
    Lines = Imports ++ lines(LastAttempt, Names, #{}, none, []),
    ok = file:write_file(filename:join(TablesDir, Module ++ ".txt"), [
        ["module ", Module, "\ntable 0\n"],
        [
            [
                lists:join($\s, [
                    Kind, integer_to_list(Offset - Base) | [field(Field, Base) || Field <- Fields]
                ]),
                $\n
            ]
         || {Kind, Offset, Fields} <- Lines
        ]
    ]).

field({offset, Offset}, Base) -> integer_to_list(Offset - Base);
field(Name, _Base) -> Name.

%% The compiler emits the code of a module again when a branch turns out not to
%% reach its target. The bytecode left to compile only grows when it does so.
last_attempt([{opcode, _, Code} = Event | Events], Left, Acc) ->
    case size(Code) < Left of
        true -> last_attempt(Events, size(Code), [Event | Acc]);
        false -> last_attempt(Events, size(Code), [Event])
    end;
last_attempt([Event | Events], Left, Acc) ->
    last_attempt(Events, Left, [Event | Acc]);
last_attempt([], _Left, Acc) ->
    lists:reverse(Acc).

%% Owners maps the label of a deferred block to the instruction it belongs to,
%% and Current is the instruction that code is being emitted for.
lines([{opcode, Offset, Code} | Events], Names, Owners, _Current, Acc) ->
    Name = maps:get(size(Code), Names),
    Line = {"op", Offset, [Name, integer_to_list(size(Code))]},
    lines(Events, Names, Owners, {Name, Offset}, [Line | Acc]);
lines([{deferred, Label} | Events], Names, Owners, Current, Acc) ->
    lines(Events, Names, Owners#{Label => Current}, Current, Acc);
lines([{flush, _, Blocks} | Events], Names, Owners, Current, Acc) ->
    Shared = maps:from_list([{Label, {shared, Name}} || {Label, Name} <- Blocks]),
    lines(Events, Names, maps:merge(Shared, Owners), Current, Acc);
lines([{label, Offset, Label} | Events], Names, Owners, Current, Acc) when is_reference(Label) ->
    case Owners of
        #{Label := {shared, Name}} ->
            lines(Events, Names, Owners, {Name, Offset}, [{"shared", Offset, [Name]} | Acc]);
        #{Label := {Name, At} = Owner} ->
            Line = {"cold", Offset, [Name, {offset, At}]},
            lines(Events, Names, Owners, Owner, [Line | Acc]);
        _ ->
            lines(Events, Names, Owners, Current, Acc)
    end;
lines([{label, Offset, 0} | Events], Names, Owners, Current, Acc) ->
    lines(Events, Names, Owners, Current, [{"end", Offset, []} | Acc]);
lines([{reuse, Offset, Target} | Events], Names, Owners, Current, Acc) ->
    lines(Events, Names, Owners, Current, [{"reuse", Offset, [{offset, Target}]} | Acc]);
lines([_ | Events], Names, Owners, Current, Acc) ->
    lines(Events, Names, Owners, Current, Acc);
lines([], _Names, _Owners, _Current, Acc) ->
    lists:reverse(Acc).

%% Key the names of the instructions by the size of the bytecode from there on.
%% The compiler reported the sizes in Starts: an instruction in between was
%% compiled together with the one before it.
names(Instructions, Starts) ->
    names(Instructions, sets:from_list(Starts, [{version, 2}]), none, #{}).

names([{Left, Name} | Instructions], Starts, Previous, Acc) ->
    case sets:is_element(Left, Starts) of
        true ->
            names(Instructions, Starts, Left, Acc#{Left => Name});
        false ->
            #{Previous := Names} = Acc,
            names(Instructions, Starts, Previous, Acc#{Previous := Names ++ "&" ++ Name})
    end;
names([], Starts, _Previous, Acc) ->
    %% Every start is that of an instruction, or this parser is wrong.
    true = sets:size(Starts) =:= map_size(Acc),
    Acc.

imports(File) ->
    {ok, {_, [{atoms, Atoms}, {"ImpT", <<_Count:32, Entries/binary>>}]}} =
        beam_lib:chunks(File, [atoms, "ImpT"]),
    Atom = maps:from_list(Atoms),
    list_to_tuple([
        {map_get(Module, Atom), map_get(Function, Atom), Arity}
     || <<Module:32, Function:32, Arity:32>> <= Entries
    ]).

%% [{size of the bytecode from this instruction on, name}]
instructions(<<Opcode, Args/binary>> = Code, Imports) ->
    {Opname, Arity} = beam_opcodes:opname(Opcode),
    Name = atom_to_list(Opname) ++ callee(callee_operand(Opname), Args, Imports),
    [{size(Code), Name} | instructions(terms(Arity, Args), Imports)];
instructions(<<>>, _Imports) ->
    [].

callee_operand(Opname) ->
    case Opname of
        call_ext -> {call, 2};
        call_ext_last -> {call, 2};
        call_ext_only -> {call, 2};
        bif0 -> {bif, 1};
        bif1 -> {bif, 2};
        bif2 -> {bif, 2};
        bif3 -> {bif, 2};
        gc_bif1 -> {bif, 3};
        gc_bif2 -> {bif, 3};
        gc_bif3 -> {bif, 3};
        _ -> none
    end.

callee(none, _Args, _Imports) ->
    "";
callee({Kind, Operand}, Args, Imports) ->
    {Index, _} = unsigned(terms(Operand - 1, Args)),
    {Module, Function, Arity} = element(Index + 1, Imports),
    case Kind of
        bif ->
            ":" ++ atom_to_list(Function);
        call ->
            case erlang:is_builtin(Module, Function, Arity) of
                true -> ":bif";
                false -> ""
            end
    end.

terms(0, Code) -> Code;
terms(Count, Code) -> terms(Count - 1, term(Code)).

%% Skip one operand in the compact term encoding
term(<<2#0001:4, 7:4, Code/binary>>) ->
    {Count, Rest} = unsigned(Code),
    terms(Count, Rest);
term(<<2#0010:4, 7:4, Code/binary>>) ->
    term(Code);
term(<<2#0011:4, 7:4, Code/binary>>) ->
    {Count, Rest} = unsigned(Code),
    terms(2 * Count, Rest);
term(<<2#0100:4, 7:4, Code/binary>>) ->
    term(Code);
term(<<2#0101:4, 7:4, Code/binary>>) ->
    terms(2, Code);
term(Code) ->
    {_, Rest} = unsigned(Code),
    Rest.

unsigned(<<Value:4, 0:1, _Tag:3, Rest/binary>>) ->
    {Value, Rest};
unsigned(<<High:3, 2#01:2, _Tag:3, Low, Rest/binary>>) ->
    {High bsl 8 bor Low, Rest};
unsigned(<<7:3, 2#11:2, _Tag:3, Code/binary>>) ->
    {Size, Rest0} = unsigned(Code),
    <<Value:(Size + 9)/unit:8, Rest/binary>> = Rest0,
    {Value, Rest};
unsigned(<<Size:3, 2#11:2, _Tag:3, Value:(Size + 2)/unit:8, Rest/binary>>) ->
    {Value, Rest}.
