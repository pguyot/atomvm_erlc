%
% SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
%

%% @doc Parse transform that makes AtomVM's JIT compiler report what it emits.
%%
%% Applied to an unmodified jit.erl on the command line of erlc:
%%
%%     erlc +'{parse_transform,census_transform}' jit.erl
%%
%% Two things change in the module, and neither changes the code it generates:
%% the functions called do what the replaced ones did, and only take notes.
%%
%% - every clause of emit_pass that matches a binary, that is every opcode,
%%   first calls census_recorder:opcode(Backend, BackendState, Bytecode)
%% - the calls to the backend that emit the jump table and the code of the
%%   imports, defer a block to the end of the module, emit the deferred blocks, or
%%   branch to code already emitted, go through the function of the same name in
%%   census_recorder, which gets the backend as an additional first argument
-module(census_transform).

-export([parse_transform/2]).

-define(RECORDED, [
    {jump_table, 2},
    {import_stubs, 1},
    {add_label, 2},
    {add_deferred_stub, 2},
    {add_deferred_raise, 5},
    {take_deferred_stubs, 1},
    {take_deferred_raises, 1},
    {jump_to_offset, 2}
]).

parse_transform(Forms, _Options) ->
    [form(Form) || Form <- Forms].

form({function, Line, emit_pass, Arity, Clauses}) when Arity >= 3 ->
    {function, Line, emit_pass, Arity, [opcode(calls(Clause)) || Clause <- Clauses]};
form({function, _, _, _, _} = Function) ->
    calls(Function);
form(Form) ->
    Form.

opcode({clause, Line, [{bin, _, _} = Code, Backend, State | Rest], Guards, Body}) ->
    Var = fun(Name) -> {var, Line, Name} end,
    Alias = fun(Pattern, Name) -> {match, Line, Pattern, Var(Name)} end,
    Note =
        {call, Line, {remote, Line, {atom, Line, census_recorder}, {atom, Line, opcode}}, [
            Var('Census_Backend'), Var('Census_State'), Var('Census_Code')
        ]},
    Patterns = [
        Alias(Code, 'Census_Code'), Alias(Backend, 'Census_Backend'), Alias(State, 'Census_State')
    ],
    {clause, Line, Patterns ++ Rest, Guards, [Note | Body]};
opcode(Clause) ->
    Clause.

%% Backend:Name(Args...) -> census_recorder:Name(Backend, Args...), at any depth
calls({call, Line, {remote, Remote, {var, _, _} = Backend, {atom, _, Name} = Function}, Args0}) ->
    Args = calls(Args0),
    case lists:member({Name, length(Args)}, ?RECORDED) of
        true ->
            {call, Line, {remote, Remote, {atom, Line, census_recorder}, Function}, [Backend | Args]};
        false ->
            {call, Line, {remote, Remote, Backend, Function}, Args}
    end;
calls(Tuple) when is_tuple(Tuple) ->
    list_to_tuple(calls(tuple_to_list(Tuple)));
calls([Head | Tail]) ->
    [calls(Head) | calls(Tail)];
calls(Other) ->
    Other.
