"""The runtime's Infinity backend: where the game's packets go, and which certificate it wants. No network."""
import hashlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'toolchain'))

HARNESS = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "runtime/net/netcfg.h"
#ifdef _WIN32
#define SET(k, v) _putenv(k "=" v)
#else
#define SET(k, v) setenv(k, v, 1)
#endif
void rt_log(const char *fmt, ...) { (void)fmt; }
uint64_t plat_now_ns(void) { return 0; }
bool nextendo_signed_in(void) { return false; }
bool nextendo_online_status(int ms, bool *allow, char *reason, size_t cap) {
    (void)ms; (void)allow; (void)reason; (void)cap; return false;
}
bool mk8_nextendo_enabled(void) { return false; }
bool game_net_config(const char *k, char *out, size_t cap) { (void)k; (void)out; (void)cap; return false; }
void game_net_config_set(const char *k, const char *v) { (void)k; (void)v; }

#define SERVER 0xCB007105u  // 203.0.113.5
#define SECOND 0xC6336402u  // 198.51.100.2

static void out(bool udp, uint32_t ip, uint16_t port, uint32_t want_ip, uint16_t want_port) {
    mk8_infinity_out(udp, &ip, &port);
    assert(ip == want_ip && port == want_port);
}
static void in(uint32_t ip, uint16_t port, uint32_t want_ip, uint16_t want_port, bool rewritten) {
    uint8_t a[16] = {0}, want[4] = {198, 51, 100, 2};
    mk8_infinity_in(&ip, &port, a, sizeof a);
    assert(ip == want_ip && port == want_port && !memcmp(a + 12, want, 4) == rewritten);
}

int main(void) {
    SET("RECOMP_NET_BACKEND", "infinity");
    SET("RECOMP_INFINITY_SERVER", "203.0.113.5:44300");
    SET("RECOMP_INFINITY_NAME", "play.example.net");
    SET("RECOMP_NET_TLS_CA", "");
    SET("RECOMP_NET_LOG_DATA", "1");
    assert(net_backend() == NET_BACKEND_INFINITY && net_real_sockets());
    assert(!net_log_data());  // the ticket
    assert(net_tls_trust() == NET_TRUST_ROOTS && !strcmp(mk8_infinity_name(), "play.example.net"));
    uint32_t ip;
    assert(net_resolve("g2b309e01-lp1.s.n.srv.nintendo.net", &ip) && ip == SERVER);
    assert(net_resolve("nncs1-%.n.n.srv.nintendo.net", &ip) && ip == SERVER);
    assert(net_resolve("nncs2-%.n.n.srv.nintendo.net", &ip) && ip == SECOND);
    assert(!net_resolve("example.com", &ip));
    assert(net_dest_allowed(SERVER) && !net_dest_allowed(SECOND) && !net_dest_allowed(0x7f000001));
    assert(net_dest_allowed_udp(0xC0000209));  // another player

    out(false, SERVER, 443, SERVER, 44300);
    out(true, SERVER, 10025, SERVER, 44300), out(true, SERVER, 10125, SERVER, 44301);
    out(true, SECOND, 10025, SERVER, 44302), out(true, SECOND, 10125, SERVER, 44303);
    out(true, SERVER, 12525, SERVER, 12525), out(true, 0xC0000209, 10025, 0xC0000209, 10025);
    in(SERVER, 44300, SERVER, 10025, false), in(SERVER, 44301, SERVER, 10125, false);
    in(SERVER, 44302, SECOND, 10025, true), in(SERVER, 44303, SECOND, 10125, true);
    in(SERVER, 12525, SERVER, 12525, false), in(0xC0000209, 44302, 0xC0000209, 44302, false);

    SET("RECOMP_NET_TLS_CA", "server.pem");
    net_config_reload();
    assert(net_tls_trust() == NET_TRUST_LOCAL_CA && !strcmp(net_tls_ca_path(), "server.pem"));
    // A server on the internet is always checked; one on this computer may have no name.
    SET("RECOMP_INFINITY_NAME", "");
    net_config_reload();
    assert(net_backend() == NET_BACKEND_OURS && !mk8_infinity_name());
    SET("RECOMP_INFINITY_SERVER", "127.0.0.1:44300");
    net_config_reload();
    assert(net_backend() == NET_BACKEND_INFINITY && net_tls_trust() == NET_TRUST_ANY);
    SET("RECOMP_INFINITY_SERVER", "127.0.0.1");
    net_config_reload();
    assert(net_backend() == NET_BACKEND_OURS);
    SET("RECOMP_NET_BACKEND", "local-nex");
    net_config_reload();
    out(true, 0x7f000001, 10025, 0x7f000001, 10025);
    return 0;
}
'''


FRIENDS = r'''
#include <assert.h>
#include "runtime/services/friend.c"
const uint8_t g_user_id[16] = {7};
void rt_log(const char *fmt, ...) { (void)fmt; }
KEvent *kernel_create_event_pair(uint32_t *w, uint32_t *r) { *w = *r = 1; return NULL; }
void kernel_host_wait_begin(void) {}
void kernel_host_wait_end(void) {}
void ipc_return_object(IpcResp *resp, Service *s) { (void)resp; (void)s; }
Service *service_new(const char *name, ServiceHandler h, void *state) { (void)name; (void)h; (void)state; return NULL; }
bool mk8_read_native_friends(Mk8Social *out) { (void)out; assert(!"Nextendo"); return false; }
NetBackend net_backend(void) { return NET_BACKEND_INFINITY; }

static Mk8GuestFriend list[4];
static uint8_t in[0x80];
static uint32_t ask(int32_t offset, uint32_t presence, bool same_game, uint32_t *result) {
    static IpcResp resp;
    IpcReq req = {.cmd = 10101, .data = in, .data_size = sizeof in, .nb = 1, .b = {{(uint64_t)(uintptr_t)list, sizeof list}}};
    memset(in, 0, sizeof in), memset(list, 0, sizeof list), memset(&resp, 0, sizeof resp);
    memcpy(in, &offset, 4), memcpy(in + 8, g_user_id, 16), memcpy(in + 24, &presence, 4), in[29] = same_game;
    friend_service(NULL, &req, &resp);
    uint32_t count;
    memcpy(&count, resp.data, 4);
    *result = resp.result;
    return count;
}
static void show(const char *text, size_t n) {
    static uint8_t presence[0xe0];
    static IpcResp resp;
    memset(presence, 0, sizeof presence), memcpy(presence + 0x20, text, n);
    IpcReq req = {.cmd = 10610, .data = in, .data_size = 24, .nx = 1, .x = {{(uint64_t)(uintptr_t)presence, sizeof presence}}};
    memset(&resp, 0, sizeof resp);
    friend_service(NULL, &req, &resp);
    assert(!resp.result);
    req.x[0].size = 0x20, friend_service(NULL, &req, &resp);
    assert(resp.result);
}

int main(void) {
    uint32_t result;
    assert(ask(0, 0, false, &result) == 0 && !result);  // the launcher has not written it yet
    static const char room[] = "GID\0" "5\0EnableJoin\0" "1";
    show(room, sizeof room);
    char shown[0x181] = {0};
    FILE *f = fopen(getenv("RECOMP_INFINITY_SHOWN"), "r");
    assert(f && fread(shown, 1, 0x180, f) == 0x180 && fgetc(f) == EOF);
    fclose(f);
    f = fopen(getenv("RECOMP_INFINITY_FRIENDS"), "w");
    fprintf(f, "2681591406612245010 2 1 %s Ana\nbroken\n77 1 1 - Bia\n88 0 0 - Cai\n99 2 1 %.382s31 Dio\n", shown, shown);
    fclose(f);
    assert(ask(0, 0, false, &result) == 4 && !result);
    assert(list[0].account == 2681591406612245010ull && !strcmp(list[0].nickname, "Ana") && list[0].valid);
    assert(list[0].status == 2 && list[0].same_game && !memcmp(list[0].app_values, room, sizeof room));
    assert(list[1].status == 1 && !list[1].app_values[0] && list[2].status == 0 && !list[2].same_game);
    assert(!list[3].app_values[0]);  // a text that does not end
    assert(ask(1, 0, true, &result) == 2 && list[0].account == 77);
    assert(ask(0, 2, false, &result) == 2 && ask(0, 3, false, &result) == 3);
    uint8_t mii[0x5e];  // a friend whose Mii the game does not have yet
    memset(mii, 0xcc, sizeof mii);
    assert(mk8_infinity_friend_mii((uint64_t)(uintptr_t)(mii + 1)) && !mk8_infinity_friend_mii(0));
    assert(mii[0] == 0xcc && mii[0x5d] == 0xcc && mii[1 + 0x10] == 'G' && !mii[1 + 0x5b]);
    return 0;
}
'''


class InfinityRuntimeTests(unittest.TestCase):
    def test_backend(self):
        self.run_harness(HARNESS, 'net/netcfg.c')

    def test_friends(self):
        self.run_harness(FRIENDS)

    def test_friend_list_patch_is_bounded(self):
        import infinity
        with tempfile.TemporaryDirectory() as tmp:
            unit = Path(tmp)/'main'/infinity.FRIEND_LIST_UNIT
            unit.parent.mkdir()
            unit.write_text('void f(Cpu *c) {\n' + infinity.FRIEND_MII_CHECK + '}\n', encoding='utf-8', newline='\n')
            with self.assertRaisesRegex(ValueError, 'verified'):
                infinity.patch_guest(unit, Path(tmp)/'out', unit)
            other = unit.with_name('main_001.c')
            self.assertIs(infinity.patch_guest(other, Path(tmp)/'out', other), other)
            digest = hashlib.sha256(unit.read_bytes()).hexdigest()
            with patch.object(infinity, 'FRIEND_LIST_SHA256', digest):
                text = infinity.patch_guest(unit, Path(tmp)/'out', unit).read_text(encoding='utf-8')
        self.assertEqual(text.count('mk8_infinity_friend_mii(friend_mii)'), 1)

    def run_harness(self, source, *units):
        from host import DEPS
        from infinity import prepare as prepare_infinity
        from native import DEFAULT_COMPILER, cflags, compiler_env
        from nextendo import prepare as prepare_nextendo
        from online_notice import prepare as prepare_online_notice
        from udp_icmp_reset import prepare as prepare_udp_icmp_reset
        if sys.platform != 'win32':
            self.skipTest('uses the Windows build dependencies')
        with tempfile.TemporaryDirectory(prefix='mk8-infinity-runtime-') as tmp:
            tmp = Path(tmp)
            runtime = tmp/'runtime'
            shutil.copytree(ROOT/'upstream/smm2recomp/recomp/runtime', runtime)
            for prepare in (prepare_udp_icmp_reset, prepare_online_notice, prepare_nextendo, prepare_infinity):
                prepare(runtime)
            harness, exe = tmp/'test.c', tmp/'test.exe'
            harness.write_text(source, encoding='utf-8')
            subprocess.check_call([
                *cflags(), '-std=gnu11', '-O1', '-UNDEBUG',
                '-I'+str(DEPS/'include'), '-L'+str(DEPS/'lib'), str(harness), *(str(runtime/unit) for unit in units),
                '-lwinpthread', '-lws2_32', '-o', str(exe)], env=compiler_env())
            subprocess.check_call([str(exe)], env={**compiler_env(), 'RECOMP_INFINITY_FRIENDS': str(tmp/'friends'),
                                                    'RECOMP_INFINITY_SHOWN': str(tmp/'shown')})


if __name__ == '__main__':
    unittest.main()
