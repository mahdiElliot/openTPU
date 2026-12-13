// Bare-metal TCP transport for the openTPU Engine. Little-endian protocol:
// request {op, physical_address, length, reserved}; response {error, bytes}.
// op 1 writes, 2 reads, 3 runs; 6 uploads/runs/reads, 8 queries capabilities.
#include <stdint.h>
#include <string.h>
#include "lwip/tcp.h"
#include "xil_cache.h"
#include "xil_io.h"
#include "xil_printf.h"
#include "xtime_l.h"
#include "netif/xadapter.h"
#ifdef OTPU_BOARD_AUDIO
#include "audio_board.h"
#endif

#define CSR 0x80000000U
#define MAX_TRANSFER (16U << 20)
static struct tcp_pcb *client;
static uint32_t header[4], arguments[8], reply[16];
static unsigned header_bytes, argument_bytes;
static uint32_t operation, address, remaining;
static unsigned char *transmit;
static uint32_t transmit_bytes;
static unsigned run_phase;
static XTime run_started;
static uint32_t crc_table[256];
static uint32_t execute_descriptor[13];
static unsigned execute_descriptor_bytes;
static uint32_t execute_program_left, execute_input_left, execute_write_address;
static uint32_t execute_output_address, execute_output_bytes;
static unsigned execute_mode;
extern struct netif *echo_netif;
void tcp_fasttmr(void);
void tcp_slowtmr(void);

static int valid_region(uint32_t at, uint32_t bytes) {
    uint64_t end = (uint64_t)at + bytes;
    if (bytes > MAX_TRANSFER || !bytes) return 0;
    if (at >= 0x10000000U && end <= 0x80000000ULL) return 1;
    return at >= CSR && end <= (uint64_t)CSR + 4096 && !(at & 3) && !(bytes & 3);
}

static void pump(void) {
    unsigned budget=8192;
    while (client && transmit_bytes) {
        unsigned size = tcp_sndbuf(client);
        if (size > 4096) size = 4096;
        if (size > transmit_bytes) size = transmit_bytes;
        if (size > budget) size = budget;
        if (!size) break;
        if (tcp_write(client, transmit, size, TCP_WRITE_FLAG_COPY) != ERR_OK) break;
        transmit += size;
        transmit_bytes -= size;
        budget -= size;
        if(!budget)break;
    }
    if (client) tcp_output(client);
}

static void response(uint32_t error, void *data, uint32_t bytes) {
    uint32_t prefix[2] = {error, bytes};
    if (!client) return;
    if (tcp_write(client, prefix, sizeof(prefix), TCP_WRITE_FLAG_COPY) != ERR_OK) {
        tcp_abort(client); client = NULL; return;
    }
    transmit = data;
    transmit_bytes = bytes;
    header_bytes = 0;
    operation = 0;
    execute_mode = 0;
    pump();
}

static void execute_response(void) {
    uint32_t prefix[2] = {0, 16 + execute_output_bytes};
    Xil_DCacheInvalidateRange(execute_output_address, execute_output_bytes);
    if (tcp_write(client, prefix, sizeof(prefix), TCP_WRITE_FLAG_COPY) != ERR_OK ||
        tcp_write(client, reply, 16, TCP_WRITE_FLAG_COPY) != ERR_OK) {
        tcp_abort(client); client = NULL; return;
    }
    transmit = (unsigned char *)(uintptr_t)execute_output_address;
    transmit_bytes = execute_output_bytes;
    header_bytes = 0; operation = 0; execute_mode = 0;
    pump();
}

static int execute_region(uint32_t at, uint32_t bytes) {
    return at >= 0x10000000U && !(at & 3) && !(bytes & 3) && valid_region(at, bytes)
        && at < CSR;
}

static int execute_description(void) {
    uint32_t code_bytes = execute_descriptor[0];
    uint64_t physical_code = 0x10000000ULL + header[1];
    if (!code_bytes || (code_bytes & 3) || code_bytes > (1U << 20) ||
        code_bytes < header[3] * 32U || physical_code >= CSR ||
        !execute_region((uint32_t)physical_code, code_bytes) ||
        !execute_region(execute_descriptor[1], execute_descriptor[2]) ||
        !execute_region(execute_descriptor[3], execute_descriptor[4]) ||
        execute_descriptor[4] > MAX_TRANSFER - 16 ||
        (uint64_t)sizeof(execute_descriptor) + code_bytes + execute_descriptor[2] != header[2]) {
        tcp_abort(client); client = NULL; return 0;
    }
    memcpy(arguments, execute_descriptor + 5, sizeof(arguments));
    execute_program_left = code_bytes;
    execute_input_left = execute_descriptor[2];
    execute_output_address = execute_descriptor[3];
    execute_output_bytes = execute_descriptor[4];
    execute_write_address = (uint32_t)physical_code;
    execute_mode = 1; operation = 9;
    return 1;
}

static void start_run(void) {
#ifdef OTPU_BOARD_AUDIO
    board_pl_invalidate();
#endif
    Xil_Out32(CSR + 8, 4);
    run_phase = 1;
    XTime_GetTime(&run_started);
}

static int begin_request(void) {
    operation = header[0]; address = header[1]; remaining = header[2];
    if (operation == 8) {
        reply[0] = 0x4f545055U; reply[1] = 2; reply[2] = 1;
#ifdef OTPU_BOARD_AUDIO
        reply[2] |= 2;
#endif
        response(0, reply, 12); return 0;
    }
#ifdef OTPU_BOARD_AUDIO
    if (operation >= 20 && operation <= 27) {
        void *data = NULL; uint32_t bytes = 0;
        int error = board_audio_command(operation, address, remaining, &data, &bytes);
        response(error, data, bytes);
        return 0;
    }
#endif
    if (operation == 6) {
        if (address >= 0x70000000U || (address & 3) ||
            remaining < sizeof(execute_descriptor) || remaining > MAX_TRANSFER ||
            !header[3] || header[3] > 4096) {
            tcp_abort(client); client = NULL; return 0;
        }
        execute_descriptor_bytes = 0;
        return 1;
    }
    if (operation == 3) {
        if (address >= 0x70000000U || !remaining || remaining > 4096) {
            response(1, NULL, 0); return 0;
        }
        argument_bytes = 0;
        return 1;
    }
    if ((operation != 1 && operation != 2 && operation != 5) || !valid_region(address, remaining)) {
        response(1, NULL, 0); return 0;
    }
    if (operation == 5) {
        if (address >= CSR) {response(1, NULL, 0); return 0;}
        Xil_DCacheInvalidateRange(address, remaining);
        const unsigned char *data = (const unsigned char *)(uintptr_t)address;
        uint32_t crc = 0xffffffffU;
        for (uint32_t i = 0; i < remaining; i++) crc = crc_table[(crc ^ data[i]) & 255] ^ (crc >> 8);
        reply[0] = crc ^ 0xffffffffU;
        response(0, reply, 4);
        return 0;
    }
    if (operation == 2) {
        if (address < CSR) {
            Xil_DCacheInvalidateRange(address, remaining);
            response(0, (void *)(uintptr_t)address, remaining);
        } else {
            if (remaining > sizeof(reply)) {response(1, NULL, 0); return 0;}
            for (unsigned i = 0; i < remaining / 4; i++) reply[i] = Xil_In32(address + i * 4);
            response(0, reply, remaining);
        }
        return 0;
    }
    return 1;
}

static err_t received(void *unused, struct tcp_pcb *pcb, struct pbuf *p, err_t error) {
    (void)unused; (void)error;
    if (!p) {
        if (client == pcb) {
#ifdef OTPU_BOARD_AUDIO
            board_audio_disconnect();
#endif
            if (run_phase) Xil_Out32(CSR + 8, 0);
            client = NULL; transmit_bytes = 0; run_phase = 0;
        }
        tcp_arg(pcb, NULL); tcp_recv(pcb, NULL);
        tcp_sent(pcb, NULL); tcp_err(pcb, NULL);
        if (tcp_close(pcb) != ERR_OK) {tcp_abort(pcb); return ERR_ABRT;}
        return ERR_OK;
    }
    if (pcb != client) {pbuf_free(p); tcp_abort(pcb); return ERR_ABRT;}
    for (struct pbuf *part = p; part; part = part->next) {
        const unsigned char *data = part->payload;
        unsigned available = part->len;
        while (available) {
            if (!client) {pbuf_free(p); return ERR_ABRT;}
            if (!operation) {
                unsigned n = 16 - header_bytes;
                if (n > available) n = available;
                memcpy((unsigned char *)header + header_bytes, data, n);
                header_bytes += n; data += n; available -= n;
                if (header_bytes == 16) begin_request();
            } else if (operation == 6) {
                unsigned n = sizeof(execute_descriptor) - execute_descriptor_bytes;
                if (n > available) n = available;
                memcpy((unsigned char *)execute_descriptor + execute_descriptor_bytes, data, n);
                execute_descriptor_bytes += n; data += n; available -= n;
                if (execute_descriptor_bytes == sizeof(execute_descriptor)) execute_description();
            } else if (operation == 9 || operation == 10) {
                uint32_t *left = operation == 9 ? &execute_program_left : &execute_input_left;
                unsigned n = *left < available ? *left : available;
                Xil_DCacheInvalidateRange(execute_write_address, n);
                memcpy((void *)(uintptr_t)execute_write_address, data, n);
                Xil_DCacheFlushRange(execute_write_address, n);
                execute_write_address += n; *left -= n; data += n; available -= n;
                if (!*left) {
                    if (operation == 9) {
                        execute_write_address = execute_descriptor[1]; operation = 10;
                    } else {
                        address = header[1]; remaining = header[3];
                        start_run(); operation = 4;
                    }
                }
            } else if (operation == 1) {
                unsigned n = remaining < available ? remaining : available;
                if (address < CSR) {
                    // PL may have changed other bytes of a previously cached
                    // line. Refresh it before a partial host input write.
                    Xil_DCacheInvalidateRange(address, n);
                    memcpy((void *)(uintptr_t)address, data, n);
                    Xil_DCacheFlushRange(address, n);
                } else {
                    // CSR requests from the host are one aligned uint32 word.
                    if (remaining != 4 || n != 4) {response(1, NULL, 0); break;}
                    uint32_t value; memcpy(&value, data, 4);
#ifdef OTPU_BOARD_AUDIO
                    board_pl_invalidate();
#endif
                    Xil_Out32(address, value);
                }
                address += n; remaining -= n; data += n; available -= n;
                if (!remaining) response(0, NULL, 0);
            } else if (operation == 3) {
                unsigned n = 32 - argument_bytes;
                if (n > available) n = available;
                memcpy((unsigned char *)arguments + argument_bytes, data, n);
                argument_bytes += n; data += n; available -= n;
                if (argument_bytes == 32) {
                    start_run();
                    operation = 4;
                }
            } else {available = 0;}
        }
    }
    if (!client) {pbuf_free(p); return ERR_ABRT;}
    tcp_recved(pcb, p->tot_len);
    pbuf_free(p);
    return ERR_OK;
}

static err_t acknowledged(void *unused, struct tcp_pcb *pcb, u16_t bytes) {
    (void)unused; (void)bytes;
    if (pcb == client) pump();
    return ERR_OK;
}

static void disconnected(void *connection, err_t error) {
    (void)error;
    // A late error from an older PCB must not detach a newer connection.
    if (client == connection) {
#ifdef OTPU_BOARD_AUDIO
        board_audio_disconnect();
#endif
        if (run_phase) Xil_Out32(CSR + 8, 0);
        client = NULL; transmit_bytes = 0; run_phase = 0;
    }
}

static err_t accepted(void *unused, struct tcp_pcb *pcb, err_t error) {
    (void)unused;
    if (error != ERR_OK) return error;
    if (client) {tcp_abort(pcb); return ERR_ABRT;}
    client = pcb; header_bytes = 0; operation = 0; run_phase = 0; transmit_bytes = 0; execute_mode = 0;
    tcp_nagle_disable(pcb);
    tcp_arg(pcb, pcb);
    tcp_recv(pcb, received); tcp_sent(pcb, acknowledged); tcp_err(pcb, disconnected);
    return ERR_OK;
}

int transfer_data(void) {
    static XTime last_fast, last_slow, last_link;
    XTime tick; XTime_GetTime(&tick);
    if (tick - last_fast >= COUNTS_PER_SECOND / 4) {tcp_fasttmr(); last_fast = tick;}
    if (tick - last_slow >= COUNTS_PER_SECOND / 2) {tcp_slowtmr(); last_slow = tick;}
    if (tick - last_link >= 5ULL * COUNTS_PER_SECOND) {eth_link_detect(echo_netif); last_link = tick;}
    if (run_phase) {
        uint32_t status = Xil_In32(CSR + 0xc);
        XTime now; XTime_GetTime(&now);
        if ((status & 0x112) || now - run_started > 180ULL * COUNTS_PER_SECOND) {
            reply[0] = status;
            Xil_Out32(CSR + 8, 0); run_phase = 0; response(2, reply, 4);
        } else if (run_phase == 1 && (status & 8)) {
            Xil_Out32(CSR + 0x10, address);
            Xil_Out32(CSR + 0x14, remaining);
            Xil_Out32(CSR + 8, 2); run_phase = 2;
        } else if (run_phase == 2 && !(status & 4)) {
            for (unsigned k = 0; k < 8; k++) Xil_Out32(CSR + 0x60 + 4 * k, arguments[k]);
            Xil_Out32(CSR + 8, 5); run_phase = 3;
        } else if (run_phase == 3 && (status & 9) == 9) {
            reply[0] = Xil_In32(CSR + 0x18); reply[1] = Xil_In32(CSR + 0x1c);
            reply[2] = Xil_In32(CSR + 0x20); reply[3] = status;
            Xil_Out32(CSR + 8, 0); run_phase = 0;
            if (execute_mode) execute_response();
            else response(0, reply, 16);
        }
    }
    pump();
#ifdef OTPU_BOARD_AUDIO
    board_audio_tick();
#endif
    return 0;
}

#ifdef OTPU_BOARD_AUDIO
void board_network_poll(void) {
    xemacif_input(echo_netif);
    transfer_data();
}
#endif

void print_app_header(void) {xil_printf("openTPU bare-metal transport: 192.168.200.2:8020\r\n");}

int start_application(void) {
    for (unsigned i = 0; i < 256; i++) {
        uint32_t crc = i;
        for (unsigned k = 0; k < 8; k++) crc = (crc >> 1) ^ (0xedb88320U & (0U - (crc & 1U)));
        crc_table[i] = crc;
    }
    struct tcp_pcb *pcb = tcp_new_ip_type(IPADDR_TYPE_V4);
    if (!pcb || tcp_bind(pcb, IP_ANY_TYPE, 8020) != ERR_OK) return -1;
    pcb = tcp_listen(pcb);
    tcp_accept(pcb, accepted);
    return 0;
}
