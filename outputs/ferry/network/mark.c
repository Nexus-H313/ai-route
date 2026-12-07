// SPDX-License-Identifier: GPL-2.0
// Attach only to the authorized user's cgroup. Mark TCP and UDP sockets for
// selected processes; nft handles only public HTTP(S), leaving loopback alone.
// Build: clang -O2 -g -target bpf -c mark.c -o mark.bpf.o
#include <linux/bpf.h>
#define SEC(s) __attribute__((section(s),used))
#define UINT_FIELD(name,n) int (*name)[n]
struct client { __u32 mark; __u32 local_port; };
struct {
    UINT_FIELD(type, BPF_MAP_TYPE_HASH);
    UINT_FIELD(max_entries, 8192);
    __u32 *key;
    struct client *value;
} clients SEC(".maps");
static void *(*lookup)(void *,const void *)=(void *)BPF_FUNC_map_lookup_elem;
static __u64 (*pid_tgid)(void)=(void *)BPF_FUNC_get_current_pid_tgid;
static long (*setsockopt)(void *,int,int,void *,int)=(void *)BPF_FUNC_setsockopt;
static __attribute__((always_inline)) inline int mark(struct bpf_sock_addr *a, int ipv6) {
    if (a->protocol != 6 && a->protocol != 17) return 1;
    __u32 tgid = pid_tgid() >> 32;
    struct client *selected = lookup(&clients,&tgid);
    if (!selected) return 1;
    __u32 value = selected->mark;
    if (a->protocol == 6 && selected->local_port && a->user_port == selected->local_port &&
        ((!ipv6 && a->user_ip4 == __builtin_bswap32(0x7f000001)) ||
         (ipv6 && !a->user_ip6[0] && !a->user_ip6[1] &&
          ((!a->user_ip6[2] && a->user_ip6[3] == __builtin_bswap32(1)) ||
           (a->user_ip6[2] == __builtin_bswap32(0xffff) && a->user_ip6[3] == __builtin_bswap32(0x7f000001)))))) {
        value ^= 0x04000000;
    } else if (a->user_port != __builtin_bswap16(443) && a->user_port != __builtin_bswap16(80)) {
        return 1;
    }
    setsockopt(a,1,36,&value,sizeof(value)); // SOL_SOCKET, SO_MARK
    return 1;
}
SEC("cgroup/connect4") int connect4(struct bpf_sock_addr *a) { return mark(a,0); }
SEC("cgroup/connect6") int connect6(struct bpf_sock_addr *a) { return mark(a,1); }
SEC("cgroup/sendmsg4") int sendmsg4(struct bpf_sock_addr *a) { return mark(a,0); }
SEC("cgroup/sendmsg6") int sendmsg6(struct bpf_sock_addr *a) { return mark(a,1); }
char ferry_license[] SEC("license")="GPL";
