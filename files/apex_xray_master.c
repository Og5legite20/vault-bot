#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <pthread.h>
#include <sys/time.h>
#include <netdb.h>
#include <arpa/inet.h>
#include <openssl/ssl.h>
#include <openssl/rand.h>
#include <zlib.h>

#define HOST      "www.sportybet.com"
#define WS_PATH   "/ws/ng/games/sporty-hero/v1/game"
#define DEVICE_ID "f39bffc3-30a6-4be6-b052-18c51e68a19d"
#define USER_AGENT "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/139.0.0.0 Mobile Safari/537.36"

#define RED    "\033[91m"
#define GREEN  "\033[92m"
#define YELLOW "\033[93m"
#define CYAN   "\033[96m"
#define RESET  "\033[0m"

char cookie_header[8192] = {0};
static SSL *ssl_ws = NULL;
static pthread_mutex_t ssl_mutex   = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t crash_mutex = PTHREAD_MUTEX_INITIALIZER;
FILE *log_file = NULL;

static volatile long long current_round_id   = 0;
static volatile long long last_crash_id      = 0;
static volatile long long active_round_id    = 0;
static volatile float     highest_multiplier = 1.00f;
static int   total_lobby_players  = 0;
static float total_lobby_stake    = 0.0f;
static int   locked_lobby_players = 0;
static float locked_lobby_stake   = 0.0f;
static float total_round_cashout  = 0.0f;
static int   flight_active        = 0;
static struct timeval round_start_time;

long long get_ms() {
    struct timeval tv;
    gettimeofday(&tv, NULL);
    return (tv.tv_sec * 1000LL) + (tv.tv_usec / 1000);
}

static void base64_encode(const unsigned char *in, size_t len, char *out) {
    static const char table[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    int i, j;
    for (i = 0, j = 0; i < (int)len; i += 3) {
        unsigned int t = (in[i] << 16) | (i+1 < (int)len ? in[i+1] << 8 : 0) | (i+2 < (int)len ? in[i+2] : 0);
        out[j++] = table[(t >> 18) & 0x3F];
        out[j++] = table[(t >> 12) & 0x3F];
        out[j++] = (i+1 < (int)len) ? table[(t >> 6) & 0x3F] : '=';
        out[j++] = (i+2 < (int)len) ? table[t & 0x3F] : '=';
    }
    out[j] = '\0';
}

void ws_send_frame(int opcode, const unsigned char *payload, size_t len) {
    unsigned char frame[65536];
    size_t pos = 0;
    frame[pos++] = 0x80 | opcode;
    if (len <= 125) frame[pos++] = 0x80 | len;
    else { frame[pos++] = 0x80 | 126; frame[pos++] = (len >> 8) & 0xFF; frame[pos++] = len & 0xFF; }
    unsigned char mask[4];
    RAND_bytes(mask, 4);
    memcpy(&frame[pos], mask, 4); pos += 4;
    for (size_t i = 0; i < len; i++) frame[pos++] = payload[i] ^ mask[i % 4];
    pthread_mutex_lock(&ssl_mutex);
    SSL_write(ssl_ws, frame, pos);
    pthread_mutex_unlock(&ssl_mutex);
}

void *heartbeat_thread(void *arg) {
    while (1) { sleep(10); ws_send_frame(0x1, (unsigned char *)"\n", 1); }
    return NULL;
}

float extract_json_val(const char *json, const char *key) {
    char search[64];
    snprintf(search, 64, "\"%s\":", key);
    char *p = strstr(json, search);
    if (!p) return 0.0;
    p += strlen(search);
    while (*p == ' ' || *p == '"' || *p == '{') p++;
    return atof(p);
}

void extract_json_str(const char *json, const char *key, char *out) {
    char search[64];
    snprintf(search, 64, "\"%s\":\"", key);
    char *p = strstr(json, search);
    if (!p) { out[0] = '\0'; return; }
    p += strlen(search);
    int i = 0;
    while (*p != '"' && i < 31) { out[i++] = *p++; }
    out[i] = '\0';
}

static void trigger_crash(long long round_id, float crash_mult) {
    pthread_mutex_lock(&crash_mutex);
    if (round_id == 0 || round_id == last_crash_id) {
        pthread_mutex_unlock(&crash_mutex);
        return;
    }
    last_crash_id = active_round_id;
    flight_active = 0;

    long long now = get_ms();
    long flight_time = 0;
    if (round_start_time.tv_sec != 0)
        flight_time = now - ((round_start_time.tv_sec * 1000LL) + (round_start_time.tv_usec / 1000));

    /* ── CRASH POINT — always prints clearly ── */
    printf("\n" RED);
    printf("╔══════════════════════════════════════════╗\n");
    printf("║  💥 CRASH  Round: %-10lld              ║\n", active_round_id);
    printf("║  Multiplier : %.2fx                        ║\n", crash_mult);
    printf("║  Flight     : %ldms                         ║\n", flight_time);
    printf("║  Cashout    : NGN %.2f               ║\n", total_round_cashout);
    printf("╚══════════════════════════════════════════╝\n");
    printf(RESET);
    fflush(stdout);

    /* ── CSV write ── */
    if (log_file) {
        fprintf(log_file, "%lld,%lld,%.2f,%ld,%d,%.2f,205,%.2f\n",
            now, active_round_id, crash_mult, flight_time,
            locked_lobby_players, locked_lobby_stake, total_round_cashout);
        fflush(log_file);
        fsync(fileno(log_file));
    }

    total_lobby_players   = 0;
    total_lobby_stake     = 0.0f;
    total_round_cashout   = 0.0f;
    round_start_time.tv_sec = 0;

    pthread_mutex_unlock(&crash_mutex);
}

void process_single_stomp_frame(unsigned char *body, int len) {
    unsigned char *gz_start = memmem(body, len, "\x1f\x8b", 2);
    char decoded_json[131072] = {0};

    if (gz_start) {
        int gz_len = len - (gz_start - body);
        z_stream strm = {0};
        strm.avail_in  = gz_len;
        strm.next_in   = gz_start;
        strm.avail_out = sizeof(decoded_json) - 1;
        strm.next_out  = (unsigned char *)decoded_json;
        inflateInit2(&strm, 15 + 32);
        int ret = inflate(&strm, Z_NO_FLUSH);
        inflateEnd(&strm);
        if (ret != Z_STREAM_END && ret != Z_OK) return;
        decoded_json[sizeof(decoded_json) - 1 - strm.avail_out] = '\0';
    } else {
        char *js = strchr((char*)body, '{');
        if (js) strncpy(decoded_json, js, sizeof(decoded_json) - 1);
        else return;
    }

    if (strlen(decoded_json) < 10) return;

    if (strstr(decoded_json, "\"messageType\":\"ROUND_WAITING\"") ||
        strstr(decoded_json, "\"messageType\":\"ROUND_NEXT\"")) {
        long long new_id = (long long)extract_json_val(decoded_json, "roundId");
        if (new_id == 0) return;
        if (new_id != current_round_id) {
            current_round_id    = new_id;
            highest_multiplier  = 1.00f;
            total_round_cashout = 0.0f;
            printf("\n" CYAN "══════════════════════════════════════════════\n");
            printf("🚀 ROUND %-10lld | BETTING PHASE OPEN\n", current_round_id);
            printf("══════════════════════════════════════════════\n" RESET);
            fflush(stdout);
        }
    }

    else if (strstr(decoded_json, "\"messageType\":\"ROUND_TOP_BETS\"")) {
        int players = (int)extract_json_val(decoded_json, "totalBet");
        if (players > 0) total_lobby_players = players;
        float top50_stake = 0.0;
        char *ptr = decoded_json;
        while ((ptr = strstr(ptr, "\"stakeAmount\":")) != NULL) {
            ptr += 14;
            top50_stake += atof(ptr);
        }
        total_lobby_stake = top50_stake;
        printf("\r" YELLOW "💰 Players:%-5d | Stake:NGN %.2f" RESET "      ", total_lobby_players, total_lobby_stake);
        fflush(stdout);
    }

    else if (strstr(decoded_json, "\"messageType\":\"ROUND_PRE_START\"")) {
        locked_lobby_players = total_lobby_players;
        locked_lobby_stake   = total_lobby_stake;
        printf("\n" YELLOW "🔒 BETTING CLOSED | Players:%d | Stake:NGN %.2f\n" RESET,
            locked_lobby_players, locked_lobby_stake);
        fflush(stdout);
    }

    else if (strstr(decoded_json, "\"messageType\":\"ROUND_ONGOING\"") && !flight_active) {
        flight_active      = 1;
        active_round_id    = current_round_id;
        highest_multiplier = 1.00f;
        gettimeofday(&round_start_time, NULL);
        printf(CYAN "🛫 TAKEOFF! Round %lld LIVE\n" RESET, active_round_id);
        fflush(stdout);
    }

    else if (strstr(decoded_json, "\"messageType\":\"CASHOUT_RECORD\"")) {
        float stake = extract_json_val(decoded_json, "stakeAmount");
        float mult  = extract_json_val(decoded_json, "cashoutCoefficient");
        pthread_mutex_lock(&crash_mutex);
        total_round_cashout += (stake * mult);
        pthread_mutex_unlock(&crash_mutex);
        char nickname[32];
        extract_json_str(decoded_json, "nickName", nickname);
        char *color = (mult < 1.50) ? RED : GREEN;
        printf("\r\033[K%s💸 %-15s @ %5.2fx | NGN %.2f%s\n",
            color, nickname, mult, (stake * mult), RESET);
        fflush(stdout);
    }

    else if (strstr(decoded_json, "\"messageType\":\"ROUND_END_WAIT\"") ||
             strstr(decoded_json, "\"messageType\":\"ROUND_ENDED\"")) {
        float crash_mult = extract_json_val(decoded_json, "currentMultiplier");
        if (crash_mult == 0.0f) crash_mult = highest_multiplier;
        if (crash_mult == 0.0f) crash_mult = 1.00f;
        trigger_crash(active_round_id, crash_mult);
    }

    else if (strstr(decoded_json, "\"currentMultiplier\"")) {
        float mult = extract_json_val(decoded_json, "currentMultiplier");
        if (mult > highest_multiplier) highest_multiplier = mult;
        printf("\r" GREEN "📈 %.2fx | Liability: NGN %.2f" RESET "      ", mult, total_round_cashout);
        fflush(stdout);
    }
}

void process_stomp_buffer(unsigned char *body, int len) {
    int pos = 0;
    while (pos < len) {
        if (body[pos] == '\n' || body[pos] == '\r' || body[pos] == '\0') { pos++; continue; }
        int frame_end = pos;
        char *cl_ptr = strstr((char *)(body + pos), "content-length:");
        int content_len = -1;
        if (cl_ptr) content_len = atoi(cl_ptr + 15);
        char *body_start = strstr((char *)(body + pos), "\n\n");
        if (body_start && content_len >= 0) {
            int header_len = (body_start - (char *)(body + pos)) + 2;
            frame_end = pos + header_len + content_len;
        } else {
            while (frame_end < len && body[frame_end] != 0x00) frame_end++;
        }
        if (frame_end > len) frame_end = len;
        int frame_len = frame_end - pos;
        if (frame_len > 0) process_single_stomp_frame(body + pos, frame_len);
        pos = frame_end;
        while (pos < len && body[pos] == 0x00) pos++;
    }
}

void *ws_engine_thread(void *arg) {
    unsigned char buf[131072];
    log_file = fopen("deep_telemetry.csv", "a");
    if (!log_file) { perror("fopen deep_telemetry.csv"); exit(1); }
    printf("[*] APEX X-RAY — DATA LINK ACTIVE\n");
    fflush(stdout);
    while (1) {
        int n = SSL_read(ssl_ws, buf, sizeof(buf) - 1);
        if (n <= 0) { printf("[!] SSL disconnected\n"); exit(1); }
        buf[n] = '\0';
        int opcode = buf[0] & 0x0F;
        unsigned char *body = buf + ((buf[1] & 0x7F) == 126 ? 4 : 2);
        int b_len = n - ((buf[1] & 0x7F) == 126 ? 4 : 2);
        if (opcode == 0x01 || opcode == 0x02) process_stomp_buffer(body, b_len);
    }
    return NULL;
}

int main() {
    strcpy(cookie_header, "sb_fs_id=d5ba5520-8e33-4c3a-9656-083a5d1e01ba; sb_fs_flag=false; _ga=GA1.1.534525927.1767269077; device-id=f39bffc3-30a6-4be6-b052-18c51e68a19d; sb_country=ng; deviceId=260101120441bdid93549189; selfExclusionCooldown=false; _ga_XL808N0Y4C=GS2.1.s1770495211$o1$g1$t1770495357$j47$l0$h0; _ga_WEQ6XTXBES=GS2.1.s1771396024$o2$g0$t1771396024$j60$l0$h0; phone=09130129079; _ga_7F6SQ9RNRQ=GS2.1.s1772974756$o1$g1$t1772974876$j13$l0$h0; _ga_Q94SXQKMPJ=GS2.1.s1772974812$o1$g1$t1772974876$j60$l0$h0; _ga_8B9BWN2XZS=GS2.1.s1774250383$o21$g1$t1774250384$j59$l0$h0; _gcl_au=1.1.340488301.1776250859; _fbp=fb.1.1776250861797.761712495621050331; _ga_NBP9M63NMT=GS2.1.s1776277792$o12$g0$t1776277805$j47$l0$h0; selfExclusionStartDate=0; _ga_B0FRZEXSQ2=GS2.1.s1776455838$o16$g0$t1776455838$j60$l0$h0; userCert=350; userId=S241026095205puid87643621; selfExclusionType=; selfExclusionEndDate=0; lastUserId=S241026095205puid87643621; locale=en; country_changed=false; user_segment=D1; accessToken=patron:id:accesstoken:88c7533ae65aec2a0643f9e69c711158w3YD3FPTemchUjPq2riH8Tt0Ax7aGl9SAOfl5pM+1dwb1F4l2CcVV5x/GqlgdkTV0g6tz7CY3o47GXCn/rV9oQ==; refreshToken=patron:id:refreshtoken:c91b73067e9a466a9a7e6ad00f6faf0b");

    SSL_library_init();
    SSL_CTX *ctx = SSL_CTX_new(TLS_client_method());
    struct addrinfo h = {0}, *res;
    h.ai_socktype = SOCK_STREAM;
    getaddrinfo(HOST, "443", &h, &res);
    int fd = socket(res->ai_family, SOCK_STREAM, 0);
    connect(fd, res->ai_addr, res->ai_addrlen);
    ssl_ws = SSL_new(ctx);
    SSL_set_fd(ssl_ws, fd);
    SSL_set_tlsext_host_name(ssl_ws, HOST);
    SSL_connect(ssl_ws);

    unsigned char k[16]; RAND_bytes(k, 16); char bk[25]; base64_encode(k, 16, bk);
    char req[8192];
    snprintf(req, 8192,
        "GET %s HTTP/1.1\r\nHost: %s\r\nOrigin: https://www.sportybet.com\r\n"
        "Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
        "Sec-WebSocket-Version: 13\r\nUser-Agent: %s\r\nCookie: %s\r\n\r\n",
        WS_PATH, HOST, bk, USER_AGENT, cookie_header);
    SSL_write(ssl_ws, req, strlen(req));
    char res_buf[4096]; SSL_read(ssl_ws, res_buf, 4096);

    char auth[8192];
    snprintf(auth, 8192,
        "CONNECT\ncountry-code:ng\nx-device-id:%s\nuser-agent:%s\n"
        "accept-version:1.2\nheart-beat:15000,15000\n"
        "user-name:{\"id\":5029909,\"puid\":\"S241026095205puid87643621\","
        "\"phone\":\"09130129079\",\"countryCode\":\"ng\","
        "\"currency\":\"NGN\",\"platformType\":\"WAP\"}\n\n",
        DEVICE_ID, USER_AGENT);
    ws_send_frame(0x1, (unsigned char *)auth, strlen(auth) + 1);

    const char *subs[] = {
        "SUBSCRIBE\nid:sub-0\ndestination:/topic/ng-round-wap\n\n",
        "SUBSCRIBE\nid:sub-1\ndestination:/topic/ng-multiplier-wap\n\n",
        "SUBSCRIBE\nid:sub-2\ndestination:/topic/country-ng-currency-NGN-round-bet-wap\n\n"
    };
    for (int i = 0; i < 3; i++)
        ws_send_frame(0x1, (unsigned char *)subs[i], strlen(subs[i]) + 1);

    pthread_t t1, t2;
    pthread_create(&t1, NULL, ws_engine_thread, NULL);
    pthread_create(&t2, NULL, heartbeat_thread, NULL);
    pthread_join(t1, NULL);
    return 0;
}
