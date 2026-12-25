/*
 * SPDX-License-Identifier: Apache-2.0 OR LGPL-2.1-or-later
 */

/*
 * QEMU plugin that counts how often every block of code is executed.
 *
 * QEMU translates a program block by block; a block is a sequence of
 * instructions that is entered at the first one and left at the last one. The
 * plugin gives each block a counter that the translated code increments, and
 * writes at the end of the program one line per block:
 *
 *     ADDRESS INSTRUCTIONS EXECUTIONS
 *
 * with the address of the first instruction in hexadecimal. From these lines
 * follows how often each instruction was executed, exactly. Code that a
 * program generates for itself is counted like any other.
 *
 *     qemu-aarch64 -plugin count_blocks.so,out=FILE PROGRAM ARGS...
 *
 * Processes that the program starts run without QEMU and are not counted.
 *
 * Needs the plugin API version 2 (QEMU 9.0) for counters per thread: threads
 * that run the same block at the same time do not lose counts.
 */

#include <glib.h>
#include <inttypes.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

#include <qemu-plugin.h>

QEMU_PLUGIN_EXPORT int qemu_plugin_version = QEMU_PLUGIN_VERSION;

/* A scoreboard is an array of counters for each thread. */
#define COUNTERS 16384

typedef struct
{
    uint64_t address;
    uint64_t instructions;
    qemu_plugin_u64 executions;
} Block;

static GMutex lock;
static GHashTable *blocks;
static struct qemu_plugin_scoreboard *scoreboard;
static size_t used = COUNTERS;
static char *path;
static pid_t pid;

static guint block_hash(gconstpointer v)
{
    const Block *block = v;
    return (guint) ((block->address >> 2) * 31 + block->instructions);
}

static gboolean block_equal(gconstpointer a, gconstpointer b)
{
    const Block *x = a;
    const Block *y = b;
    return x->address == y->address && x->instructions == y->instructions;
}

static void translated(qemu_plugin_id_t id, struct qemu_plugin_tb *tb)
{
    (void) id;
    Block key = {
        .address = qemu_plugin_tb_vaddr(tb),
        .instructions = qemu_plugin_tb_n_insns(tb),
    };

    g_mutex_lock(&lock);
    Block *block = g_hash_table_lookup(blocks, &key);
    if (block == NULL) {
        if (used == COUNTERS) {
            scoreboard = qemu_plugin_scoreboard_new(COUNTERS * sizeof(uint64_t));
            used = 0;
        }
        block = g_new(Block, 1);
        *block = key;
        block->executions.score = scoreboard;
        block->executions.offset = used++ * sizeof(uint64_t);
        g_hash_table_insert(blocks, block, block);
    }
    g_mutex_unlock(&lock);

    qemu_plugin_register_vcpu_tb_exec_inline_per_vcpu(
        tb, QEMU_PLUGIN_INLINE_ADD_U64, block->executions, 1);
}

static void finished(qemu_plugin_id_t id, void *data)
{
    (void) id;
    (void) data;

    /* A process forked from the program has the plugin, too. */
    if (getpid() != pid) {
        return;
    }
    FILE *file = fopen(path, "w");
    if (file == NULL) {
        perror(path);
        return;
    }
    g_mutex_lock(&lock);
    GHashTableIter iter;
    gpointer value;
    g_hash_table_iter_init(&iter, blocks);
    while (g_hash_table_iter_next(&iter, NULL, &value)) {
        const Block *block = value;
        uint64_t executions = qemu_plugin_u64_sum(block->executions);
        if (executions != 0) {
            fprintf(file, "%" PRIx64 " %" PRIu64 " %" PRIu64 "\n", block->address,
                block->instructions, executions);
        }
    }
    g_mutex_unlock(&lock);
    /* The last line says that the file is complete. */
    fprintf(file, "end\n");
    fclose(file);
}

QEMU_PLUGIN_EXPORT int qemu_plugin_install(
    qemu_plugin_id_t id, const qemu_info_t *info, int argc, char **argv)
{
    (void) info;
    for (int i = 0; i < argc; i++) {
        if (g_str_has_prefix(argv[i], "out=")) {
            path = g_strdup(argv[i] + strlen("out="));
        }
    }
    if (path == NULL) {
        fprintf(stderr, "count_blocks: out=FILE is missing\n");
        return -1;
    }
    pid = getpid();
    blocks = g_hash_table_new(block_hash, block_equal);
    qemu_plugin_register_vcpu_tb_trans_cb(id, translated);
    qemu_plugin_register_atexit_cb(id, finished, NULL);
    return 0;
}
