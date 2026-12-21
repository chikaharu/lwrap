// bag8 - the bag8/raw8 semantics as a resident, with the
// subcommands read / store / drop / defrag / rewind / compact.
// rewind is the rollback verb (1.19.0): it appends compensating
// generations so the bag's present logical state becomes its
// state at a record prefix -- rollback itself in the append-
// generation form, no record moves, history preserved.
// compact is the physical defrag (1.19.0): the resolved state
// is written fresh (header + winning records in line order)
// and renamed into place -- the put-shaped defrag; history is
// discarded. defrag (the fold) remains the non-destructive
// settlement. read takes an
// optional fifth argument, a generation cap (max_records): the
// generation resolution then considers only the first N records
// of the bag -- a rewind read over the append-generation chain,
// non-destructive, the bag's bytes untouched (server 1.18.0).
// This is a line-by-line
// port of the Python implementation in mcp_server.py (1.8.0):
// header 48B (magic "LCARRY8\0", total_len u64 LE, sha256 32B),
// records of 16B (tag u64 LE = line number, top bit = tombstone;
// data 8B). Generations: a later record wins, a tombstone deletes.
// The .fold.json ledger (format "lwrap-fold8-1") settles a bag's
// digest until the bag grows again.
#include "resident.h"
#include "sha256.h"

#define CAP8 (4 * 1024 * 1024)
#define MAXE 262141
#define FOLDBUF (16 * 1024 * 1024)
static const char MAGIC[8] = {'L','C','A','R','R','Y','8','\0'};

static unsigned char blob[CAP8 + 64];
static u64 blob_len;
static u64 total_len_g;
static unsigned __int128 nlines_g;
static const unsigned char* want_sha_g;

static u64 e_line[MAXE];
static u32 e_off[MAXE];
static unsigned char e_tomb[MAXE];
static unsigned char e_data[MAXE][8];
static u64 e_count;
static u32 eord[MAXE];

static u64 u_line[MAXE];
static unsigned char u_present[MAXE];
static unsigned char u_deleted[MAXE];
static u32 u_woff[MAXE];
static unsigned char u_wdata[MAXE][8];
static u64 u_count;
static u64 f_line[MAXE];
static unsigned char f_present[MAXE];
static unsigned char f_wdata[MAXE][8];
static u64 f_count;
static unsigned char compactbuf[CAP8 + 64];
static u64 present_count_g;
static u64 generations_g;

static unsigned char outbuf[CAP8];
static unsigned char foldbuf[FOLDBUF];
static char fold_sha[65];
static int fold_ok, fold_has_sha;
static unsigned __int128 fold_off_count;
static u64 fold_gaps_count;
static u64 fold_off_val[4194304];
static unsigned char fold_off_null[4194304];

static unsigned __int128 u128_divmod10(unsigned __int128 v, u32* rem){
  unsigned __int128 q = 0; unsigned __int128 r = 0;
  for(int i = 127; i >= 0; i--){
    r = (r << 1) | (unsigned __int128)((v >> i) & 1);
    if(r >= 10){ r -= 10; q |= (unsigned __int128)1 << i; }
  }
  *rem = (u32)r; return q;
}
static void fmt_u128(unsigned __int128 v, char* out){
  char t[48]; int i = 0, j = 0;
  if(!v){ out[0] = '0'; out[1] = 0; return; }
  while(v){ u32 r; v = u128_divmod10(v, &r); t[i++] = '0' + (char)r; }
  while(i) out[j++] = t[--i];
  out[j] = 0;
}
static void eb_u128(unsigned __int128 v){ char b[48]; fmt_u128(v, b); eb_s(b); }
static void hb_u128(unsigned __int128 v){ char b[48]; fmt_u128(v, b); hb_s(b); }

static u64 rd64le(const unsigned char* p){
  u64 v = 0;
  for(int i = 7; i >= 0; i--) v = (v << 8) | p[i];
  return v;
}
static void wr64le(unsigned char* p, u64 v){
  for(int i = 0; i < 8; i++){ p[i] = (unsigned char)(v & 0xff); v >>= 8; }
}

// ---- entry sort (by line, then physical index) ----
static int ecmp(u32 a, u32 b){
  if(e_line[a] != e_line[b]) return e_line[a] < e_line[b] ? -1 : 1;
  return a < b ? -1 : (a > b ? 1 : 0);
}
static void esort(u32* idx, u64 n){
  static u32 stack[256];
  int sp = 0;
  if(n == 0) return;
  stack[sp++] = 0; stack[sp++] = (u32)(n - 1);
  while(sp > 0){
    u32 hi = stack[--sp]; u32 lo = stack[--sp];
    if(lo >= hi) continue;
    u32 pivot = idx[(lo + hi) / 2];
    u32 i = lo, j = hi;
    while(i <= j){
      while(ecmp(idx[i], pivot) < 0) i++;
      while(ecmp(idx[j], pivot) > 0) j--;
      if(i <= j){ u32 t = idx[i]; idx[i] = idx[j]; idx[j] = t; i++; if(j) j--; else break; }
    }
    if(lo < j){ stack[sp++] = lo; stack[sp++] = j; }
    if(i < hi){ stack[sp++] = i; stack[sp++] = hi; }
  }
}

static long u_find(u64 line){
  u64 lo = 0, hi = u_count;
  while(lo < hi){
    u64 mid = (lo + hi) / 2;
    if(u_line[mid] == line) return (long)mid;
    if(u_line[mid] < line) lo = mid + 1; else hi = mid;
  }
  return -1;
}

// Parse blob[0..blob_len) as a bag. On error, dies with the
// Python _bag_parse message wrapped in "(in PATH)".
static void parse_bag_or_die(const char* path){
  if(blob_len < 48 || ((blob_len - 48) % 16) != 0){
    eb_reset(); eb_s("not_line8_bag_format: bad length ");
    eb_u(blob_len); eb_s(" (in "); eb_s(path); eb_s(")"); die_flush();
  }
  total_len_g = rd64le(blob + 8);
  want_sha_g = blob + 16;
  nlines_g = (unsigned __int128)(total_len_g + 7) / 8;
  e_count = 0;
  for(u64 off = 48; off + 16 <= blob_len; off += 16){
    u64 raw = rd64le(blob + off);
    u64 line = raw & 0x7fffffffffffffffULL;
    if(line < 1 || (unsigned __int128)line > nlines_g){
      eb_reset(); eb_s("not_line8_bag_format: tag "); eb_u(line);
      eb_s(" is not a line of 1.."); eb_u128(nlines_g);
      eb_s(" (in "); eb_s(path); eb_s(")"); die_flush();
    }
    e_line[e_count] = line;
    e_off[e_count] = (u32)off;
    e_tomb[e_count] = (raw >> 63) ? 1 : 0;
    for(int k = 0; k < 8; k++) e_data[e_count][k] = blob[off + 8 + k];
    e_count++;
  }
}

static void resolve_bag(void){
  for(u64 i = 0; i < e_count; i++) eord[i] = (u32)i;
  esort(eord, e_count);
  u_count = 0;
  for(u64 i = 0; i < e_count; i++){
    u64 ln = e_line[eord[i]];
    if(u_count == 0 || u_line[u_count - 1] != ln){
      u_line[u_count] = ln;
      u_present[u_count] = 0;
      u_deleted[u_count] = 0;
      u_count++;
    }
  }
  generations_g = 0;
  present_count_g = 0;
  for(u64 i = 0; i < e_count; i++){
    long ui = u_find(e_line[i]);
    if(u_present[ui] || u_deleted[ui]) generations_g++;
    if(e_tomb[i]){
      if(u_present[ui]){ u_present[ui] = 0; present_count_g--; }
      u_deleted[ui] = 1;
    } else {
      if(!u_present[ui]){ u_present[ui] = 1; present_count_g++; }
      u_deleted[ui] = 0;
      u_woff[ui] = e_off[i];
      for(int k = 0; k < 8; k++) u_wdata[ui][k] = e_data[i][k];
    }
  }
}

// ---- minimal fold-ledger JSON reader ----
// Accepts the fixed shape written by Python json.dump and by this
// resident's defrag. Any parse failure means "no fold", matching
// _load_fold returning None.
static const unsigned char* fj_ws(const unsigned char* p, const unsigned char* end){
  while(p < end && (*p==' '||*p=='\t'||*p=='\n'||*p=='\r')) p++;
  return p;
}
static const unsigned char* fj_string(const unsigned char* p, const unsigned char* end,
                                      char* out, u64 outcap){
  // p points just past the opening quote. Returns past the close.
  u64 n = 0;
  while(p < end && *p != '"'){
    unsigned char c = *p++;
    if(c == '\\' && p < end){
      unsigned char e = *p++;
      if(e == 'n') c = '\n'; else if(e == 't') c = '\t';
      else if(e == 'r') c = '\r'; else c = e;
    }
    if(n + 1 < outcap) out[n++] = (char)c;
  }
  if(p < end) p++;
  if(outcap) out[n] = 0;
  return p;
}
static const unsigned char* fj_find_key(const unsigned char* txt, u64 len, const char* key){
  // locate "key" followed by ':' at any depth (the fold shape is
  // flat, so the first hit is the member). Returns pointer to the
  // value, or NULL.
  u64 klen = slen(key);
  for(u64 i = 0; i + klen + 2 <= len; i++){
    if(txt[i] == '"' && (i == 0 || txt[i-1] == '{' || txt[i-1] == ',' || txt[i-1] == ' ' || txt[i-1] == '\n')){
      u64 j = 0;
      while(j < klen && txt[i + 1 + j] == (unsigned char)key[j]) j++;
      if(j == klen && txt[i + 1 + klen] == '"'){
        const unsigned char* p = fj_ws(txt + i + 1 + klen + 1, txt + len);
        if(p < txt + len && *p == ':') return fj_ws(p + 1, txt + len);
      }
    }
  }
  return 0;
}
static int fj_number(const unsigned char* p, const unsigned char* end, u64* out){
  if(p >= end || !(*p >= '0' && *p <= '9')) return 0;
  u64 v = 0;
  while(p < end && *p >= '0' && *p <= '9'){ v = v * 10 + (u64)(*p - '0'); p++; }
  *out = v;
  return 1;
}

static void load_fold(const char* bagpath, u64 bag_size){
  fold_ok = 0; fold_has_sha = 0; fold_sha[0] = 0;
  fold_off_count = 0; fold_gaps_count = 0;
  static char fp[4112];
  u64 a = 0;
  while(bagpath[a] && a < sizeof(fp) - 12){ fp[a] = bagpath[a]; a++; }
  const char* suf = ".fold.json";
  while(*suf) fp[a++] = *suf++;
  fp[a] = 0;
  long fd = sys_open(fp, O_RDONLY_, 0);
  if(fd < 0) return;
  u64 total = 0;
  long r = read_all((int)fd, foldbuf, FOLDBUF, &total);
  sys_close((int)fd);
  if(r < 0) return;  // unreadable or over the fold cap: no fold
  const unsigned char* end = foldbuf + total;
  const unsigned char* v;
  char sval[128];
  v = fj_find_key(foldbuf, total, "format");
  if(!v || *v != '"') return;
  fj_string(v + 1, end, sval, sizeof sval);
  if(!s_eq(sval, "lwrap-fold8-1")) return;
  u64 bs = 0;
  v = fj_find_key(foldbuf, total, "bag_size");
  if(!v || !fj_number(v, end, &bs)) return;
  if(bs != bag_size) return;
  v = fj_find_key(foldbuf, total, "sha256");
  if(v){
    if(*v == '"'){
      fj_string(v + 1, end, fold_sha, sizeof fold_sha);
      fold_has_sha = fold_sha[0] != 0;
    }
  }
  v = fj_find_key(foldbuf, total, "gaps");
  if(v && *v == '['){
    const unsigned char* p = fj_ws(v + 1, end);
    u64 cnt = 0;
    if(p < end && *p == ']'){ fold_gaps_count = 0; }
    else {
      for(;;){
        u64 dummy;
        if(!fj_number(p, end, &dummy)) break;
        cnt++;
        while(p < end && *p >= '0' && *p <= '9') p++;
        p = fj_ws(p, end);
        if(p < end && *p == ','){ p = fj_ws(p + 1, end); continue; }
        break;
      }
      fold_gaps_count = cnt;
    }
  }
  v = fj_find_key(foldbuf, total, "offsets");
  if(v && *v == '['){
    const unsigned char* p = fj_ws(v + 1, end);
    unsigned __int128 cnt = 0;
    int bad = 0;
    if(p < end && *p == ']'){ cnt = 0; }
    else {
      for(;;){
        if(cnt >= 4194304){ bad = 1; break; }
        if(p + 4 <= end && p[0]=='n' && p[1]=='u' && p[2]=='l' && p[3]=='l'){
          fold_off_null[cnt] = 1; fold_off_val[cnt] = 0; p += 4;
        } else {
          u64 num;
          if(!fj_number(p, end, &num)){ bad = 1; break; }
          fold_off_null[cnt] = 0; fold_off_val[cnt] = num;
          while(p < end && *p >= '0' && *p <= '9') p++;
        }
        cnt++;
        p = fj_ws(p, end);
        if(p < end && *p == ','){ p = fj_ws(p + 1, end); continue; }
        if(p < end && *p == ']') break;
        bad = 1; break;
      }
    }
    if(!bad) fold_off_count = cnt;
  }
  fold_ok = 1;
}

// ---- shared command helpers ----

static void fmt_i128(__int128 v, char* out){
  if(v < 0){
    out[0] = '-';
    fmt_u128((unsigned __int128)(-(v + 1)) + 1, out + 1);
  } else fmt_u128((unsigned __int128)v, out);
}
static void eb_i128(__int128 v){ char b[48]; fmt_i128(v, b); eb_s(b); }
static void die_range(i64 start, __int128 endv,
                      unsigned __int128 nlines, const char* path){
  eb_reset(); eb_s("line_out_of_range: ["); eb_i(start); eb_s(", ");
  eb_i128(endv); eb_s("] of "); eb_u128(nlines);
  eb_s(" lines, numbered from 1 (in "); eb_s(path); eb_s(")");
  die_flush();
}
static void die_missing(unsigned __int128 n, const char* path){
  eb_reset(); eb_s("missing_line_number: "); eb_u128(n);
  eb_s(" (in "); eb_s(path); eb_s(")"); die_flush();
}
static void die_write_failed(const char* path){
  eb_reset(); eb_s("write_failed: "); eb_s(path); die_flush();
}

static void ensure_parent(const char* path){
  static char pre[4096];
  u64 len = slen(path);
  for(u64 i = 1; i < len; i++){
    if(path[i] == '/'){
      if(i >= sizeof(pre)) die_write_failed(path);
      for(u64 k = 0; k < i; k++) pre[k] = path[k];
      pre[i] = 0;
      struct kstat st;
      if(xlstat(pre, &st) >= 0){
        if(M_ISLNK(st.mode)){
          eb_reset(); eb_s("path_escapes_room: parent of "); eb_s(path);
          eb_s(" resolves outside the room"); die_flush();
        }
        if(!M_ISDIR(st.mode)){
          eb_reset(); eb_s("not_a_directory: "); eb_s(pre); die_flush();
        }
      } else {
        if(sc2(SYS_mkdir, (long)pre, 0777) < 0 && xlstat(pre, &st) < 0)
          die_write_failed(path);
      }
    }
  }
}

// Open an existing bag for store/drop/defrag (or create the header
// in memory when create_total >= 0). Mirrors Python _open_bag.
static void open_bag(const char* path, int creating, u64 create_total){
  struct kstat st; int flink = 0;
  int rc = walk_path(path, &st, &flink);
  if(rc == 2 || flink) die_escapes(path);
  if(rc == 0){
    if(xstat(path, &st) < 0) die_not_found(path);
    if(M_ISDIR(st.mode)){
      eb_reset(); eb_s("not_a_file: "); eb_s(path);
      eb_s(" is a directory"); die_flush();
    }
    if(st.size > CAP8){
      eb_reset(); eb_s("file_too_large: "); eb_s(path);
      eb_s(" (cap 4194304)"); die_flush();
    }
    long fd = sys_open(path, O_RDONLY_, 0);
    if(fd < 0) die_not_found(path);
    u64 total = 0;
    long r = read_all((int)fd, blob, CAP8, &total);
    sys_close((int)fd);
    if(r < 0){
      eb_reset(); eb_s("file_too_large: "); eb_s(path);
      eb_s(" (cap 4194304)"); die_flush();
    }
    blob_len = total;
    int is_bag = blob_len >= 8;
    if(is_bag){ for(int k = 0; k < 8; k++) if(blob[k] != (unsigned char)MAGIC[k]) is_bag = 0; }
    if(!is_bag){
      eb_reset(); eb_s("not_line8_bag_format: "); eb_s(path);
      eb_s(" exists and is not a bag8"); die_flush();
    }
    parse_bag_or_die(path);
    return;
  }
  // does not exist
  if(!creating) die_not_found(path);
  ensure_parent(path);
  blob_len = 48;
  for(int k = 0; k < 8; k++) blob[k] = (unsigned char)MAGIC[k];
  wr64le(blob + 8, create_total);
  for(int k = 16; k < 48; k++) blob[k] = 0;
  total_len_g = create_total;
  want_sha_g = blob + 16;
  nlines_g = (unsigned __int128)(create_total + 7) / 8;
  e_count = 0;
}

// Stream the logical content (winners of lines 1..nlines, in
// order, truncated to total_len bytes) into a digest. The caller
// guarantees every line is present.
static void logical_sha(unsigned char digest[32]){
  SHA256_CTX ctx;
  sha256_init(&ctx);
  unsigned __int128 remaining = total_len_g;
  u64 ui = 0;
  for(unsigned __int128 n = 1; n <= nlines_g && remaining > 0; n++){
    while(ui < u_count && (unsigned __int128)u_line[ui] < n) ui++;
    if(ui >= u_count || (unsigned __int128)u_line[ui] != n) break;
    u64 feed = 8;
    if((unsigned __int128)feed > remaining) feed = (u64)remaining;
    sha256_update(&ctx, u_wdata[ui], feed);
    remaining -= feed;
    ui++;
  }
  sha256_final(&ctx, digest);
}

// ---- read ----
static int cmd_read(const char* path, const char* s_arg, const char* e_arg,
                    const char* cap_arg){
  int cap_set = 0;
  u64 cap = 0;
  if(!s_eq(cap_arg, "D")){
    i64 cv;
    if(!parse_py_int(cap_arg, &cv) || cv < 0){
      eb_reset(); eb_s("bad_argument: max_records must be a "
                       "non-negative integer"); die_flush();
    }
    cap_set = 1;
    cap = (u64)cv;
  }
  struct kstat st; int flink = 0;
  int rc = walk_path(path, &st, &flink);
  if(rc == 2 || flink) die_escapes(path);
  if(rc == 1) die_not_found(path);
  if(xstat(path, &st) < 0) die_not_found(path);
  if(M_ISDIR(st.mode)){
    eb_reset(); eb_s("not_a_file: "); eb_s(path);
    eb_s(" is a directory"); die_flush();
  }
  if(st.size > CAP8){
    eb_reset(); eb_s("file_too_large: "); eb_s(path); eb_s(" is ");
    eb_i(st.size); eb_s(" bytes (cap 4194304)"); die_flush();
  }
  i64 start, endv = 0;
  int end_set = 0;
  if(s_eq(s_arg, "D")) start = 1;
  else if(!parse_py_int(s_arg, &start)){
    eb_reset(); eb_s("bad_argument: start/end must be integers"); die_flush();
  }
  if(!s_eq(e_arg, "D")){
    if(!parse_py_int(e_arg, &endv)){
      eb_reset(); eb_s("bad_argument: start/end must be integers"); die_flush();
    }
    end_set = 1;
  }
  long fd = sys_open(path, O_RDONLY_, 0);
  if(fd < 0) die_not_found(path);
  u64 ftot = 0;
  long rr = read_all((int)fd, blob, CAP8, &ftot);
  sys_close((int)fd);
  if(rr < 0){
    eb_reset(); eb_s("file_too_large: "); eb_s(path); eb_s(" is ");
    eb_u(ftot); eb_s(" bytes (cap 4194304)"); die_flush();
  }
  blob_len = ftot;
  int is_bag = blob_len >= 8;
  if(is_bag){ for(int k = 0; k < 8; k++) if(blob[k] != (unsigned char)MAGIC[k]) is_bag = 0; }

  if(!is_bag){
    if(cap_set){
      eb_reset(); eb_s("max_records_on_raw8: "); eb_s(path);
      eb_s(" is raw8; generations exist only in bag8"); die_flush();
    }
    unsigned __int128 nlines = (unsigned __int128)(blob_len + 7) / 8;
    __int128 end = end_set ? (__int128)endv : (__int128)nlines;
    if(start < 1 || end < (__int128)start || end > (__int128)nlines)
      die_range(start, end, nlines, path);
    u64 e64 = (u64)end;
    u64 off = 8 * ((u64)start - 1);
    u64 want = 8 * (e64 - (u64)start + 1);
    u64 avail = blob_len - off;
    u64 cnt = want < avail ? want : avail;
    int binary = 0;
    for(u64 i = 0; i < cnt; i++) if(blob[off + i] == 0){ binary = 1; break; }
    hb_reset();
    hb_kv_s("format", "raw8");
    hb_kv_i("start", start);
    hb_kv_u("end", e64);
    hb_s("lines_total="); hb_u128(nlines); hb_ch('\n');
    hb_kv_s("via", "arithmetic");
    hb_kv_s("kind", binary ? "b" : "t");
    hb_kv_u("byte_length", cnt);
    emit_frame(blob + off, cnt);
    return 0;
  }

  // bag8
  if(blob_len < 48 || ((blob_len - 48) % 16) != 0){
    eb_reset(); eb_s("not_line8_bag_format: "); eb_s(path);
    eb_s(" (bad length "); eb_u(blob_len); eb_s(")"); die_flush();
  }
  total_len_g = rd64le(blob + 8);
  want_sha_g = blob + 16;
  nlines_g = (unsigned __int128)(total_len_g + 7) / 8;
  __int128 end = end_set ? (__int128)endv : (__int128)nlines_g;
  if(start < 1 || end < (__int128)start || end > (__int128)nlines_g)
    die_range(start, end, nlines_g, path);
  int shape = (((blob_len - 48) % 16) == 0)
              && ((unsigned __int128)((blob_len - 48) / 16) == nlines_g);
  if(cap_set && cap < (u64)((blob_len - 48) / 16)) shape = 0;
  if(shape){
    u64 e64 = (u64)end;  // end <= nlines == record count here
    u64 outn = 0;
    int ok = 1;
    for(u64 n = (u64)start; n <= e64; n++){
      u64 off = 48 + 16 * (n - 1);
      if(rd64le(blob + off) != n){ ok = 0; break; }
      for(int k = 0; k < 8; k++) outbuf[outn++] = blob[off + 8 + k];
      if(n == e64) break;
    }
    if(ok){
      unsigned __int128 rem = (unsigned __int128)total_len_g
                              - (unsigned __int128)8 * ((u64)start - 1);
      if(total_len_g <= 8 * ((u64)start - 1)) outn = 0;
      else if(rem < (unsigned __int128)outn) outn = (u64)rem;
      int verified = 0;
      const char* via_d = "";
      load_fold(path, blob_len);
      if(fold_ok && fold_has_sha && fold_gaps_count == 0
         && fold_off_count == nlines_g){
        int nonull = 1;
        for(u64 i = 0; i < (u64)nlines_g; i++)
          if(fold_off_null[i]){ nonull = 0; break; }
        if(nonull){
          SHA256_CTX ctx; sha256_init(&ctx);
          unsigned __int128 remaining = total_len_g;
          for(u64 i = 0; i < (u64)nlines_g && remaining > 0; i++){
            u64 o = fold_off_val[i];
            u64 sl = 0;
            if(o + 8 < blob_len){
              sl = blob_len - (o + 8);
              if(sl > 8) sl = 8;
            }
            if((unsigned __int128)sl > remaining) sl = (u64)remaining;
            sha256_update(&ctx, blob + o + 8, sl);
            remaining -= sl;
          }
          unsigned char dig[32]; char hex[65];
          sha256_final(&ctx, dig); sha256_hex(dig, hex);
          if(!s_eq(hex, fold_sha)){
            eb_reset(); eb_s("digest_mismatch: "); eb_s(path);
            eb_s(" (bag data does not match its fold)"); die_flush();
          }
          verified = 1; via_d = "fold";
        }
      }
      int binary = 0;
      for(u64 i = 0; i < outn; i++) if(outbuf[i] == 0){ binary = 1; break; }
      hb_reset();
      hb_kv_s("format", "bag8");
      hb_kv_i("start", start);
      hb_kv_u("end", e64);
      hb_s("lines_total="); hb_u128(nlines_g); hb_ch('\n');
      hb_s("records="); hb_u128(nlines_g); hb_ch('\n');
      hb_kv_u("generations", 0);
      hb_kv_s("via", "arithmetic_fold");
      hb_kv_u("digest_verified", (u64)verified);
      hb_kv_s("digest_via", via_d);
      hb_kv_s("kind", binary ? "b" : "t");
      hb_kv_u("byte_length", outn);
      if(cap_set) hb_kv_u("max_records", cap);
      emit_frame(outbuf, outn);
      return 0;
    }
  }
  // scan path
  parse_bag_or_die(path);
  u64 records_total = e_count;
  int capped = cap_set && cap < e_count;
  if(capped) e_count = cap;
  resolve_bag();
  for(unsigned __int128 n = (unsigned __int128)start; n <= end; n++){
    int present = 0;
    if(n <= (unsigned __int128)0xffffffffffffffffULL){
      long ui = u_find((u64)n);
      present = ui >= 0 && u_present[ui];
    }
    if(!present) die_missing(n, path);
    if(n == end) break;
  }
  int complete = (nlines_g == (unsigned __int128)present_count_g);
  int verified = 0;
  const char* via_d = "";
  unsigned char got_dig[32]; char got_hex[65];
  if(complete && !capped){
    // A capped (rewound) resolution is never digest-verified:
    // the fold ledger and the header both describe the bag's
    // settled states, not a mid-chain era.
    logical_sha(got_dig);
    sha256_hex(got_dig, got_hex);
    int clean_shape = shape && generations_g == 0;
    if(clean_shape){
      int want_zero = 1;
      for(int k = 0; k < 32; k++) if(want_sha_g[k]){ want_zero = 0; break; }
      if(!want_zero){
        int same = 1;
        for(int k = 0; k < 32; k++) if(got_dig[k] != want_sha_g[k]) same = 0;
        if(!same){
          eb_reset(); eb_s("digest_mismatch: "); eb_s(path);
          eb_s(" (bag data does not match its header)"); die_flush();
        }
        verified = 1; via_d = "header";
      }
    } else {
      load_fold(path, blob_len);
      if(fold_ok && fold_has_sha){
        if(!s_eq(got_hex, fold_sha)){
          eb_reset(); eb_s("digest_mismatch: "); eb_s(path);
          eb_s(" (bag data does not match its fold)"); die_flush();
        }
        verified = 1; via_d = "fold";
      }
    }
  }
  u64 outn = 0;
  for(unsigned __int128 n = (unsigned __int128)start; n <= end; n++){
    long ui = u_find((u64)n);
    for(int k = 0; k < 8; k++) outbuf[outn++] = u_wdata[ui][k];
    if(n == end) break;
  }
  if(total_len_g <= 8 * ((u64)start - 1)) outn = 0;
  else {
    unsigned __int128 rem = (unsigned __int128)total_len_g
                            - (unsigned __int128)8 * ((u64)start - 1);
    if(rem < (unsigned __int128)outn) outn = (u64)rem;
  }
  int binary = 0;
  for(u64 i = 0; i < outn; i++) if(outbuf[i] == 0){ binary = 1; break; }
  hb_reset();
  hb_kv_s("format", "bag8");
  hb_kv_i("start", start);
  hb_s("end="); hb_u128(end); hb_ch('\n');
  hb_s("lines_total="); hb_u128(nlines_g); hb_ch('\n');
  hb_kv_u("records", e_count);
  hb_kv_u("generations", generations_g);
  hb_kv_s("via", "scan");
  hb_kv_u("digest_verified", (u64)verified);
  hb_kv_s("digest_via", via_d);
  hb_kv_s("kind", binary ? "b" : "t");
  hb_kv_u("byte_length", outn);
  if(cap_set){
    hb_kv_u("max_records", cap);
    hb_kv_u("records_total", records_total);
  }
  emit_frame(outbuf, outn);
  return 0;
}

// ---- store ----
static int cmd_store(const char* path, const char* line_arg){
  i64 line;
  if(!parse_py_int(line_arg, &line) || line < 1){
    eb_reset(); eb_s("bad_argument: line must be an integer"); die_flush();
  }
  unsigned char data[16];
  u64 dtot = 0;
  {
    unsigned char tmp[256]; long n;
    while((n = sys_read(0, tmp, sizeof tmp)) > 0){
      for(long k = 0; k < n; k++){ if(dtot < sizeof(data)) data[dtot] = tmp[k]; dtot++; }
    }
  }
  if(dtot < 1 || dtot > 8){
    eb_reset(); eb_s("bad_argument: a line is 1..8 bytes, got ");
    eb_u(dtot); die_flush();
  }
  u64 create_total = 8 * ((u64)line - 1) + dtot;
  struct kstat st0; int fl0 = 0;
  int existed = walk_path(path, &st0, &fl0) == 0;
  open_bag(path, 1, create_total);
  unsigned __int128 nt = total_len_g;
  unsigned __int128 cand = (unsigned __int128)8 * ((u64)line - 1) + dtot;
  if(cand > nt) nt = cand;
  u64 new_total = nt > (unsigned __int128)0xffffffffffffffffULL
                  ? 0xffffffffffffffffULL : (u64)nt;
  unsigned char record[16];
  wr64le(record, (u64)line);
  for(int k = 0; k < 8; k++) record[8 + k] = (k < (long)dtot) ? data[k] : 0;
  if(!existed){
    wr64le(blob + 8, new_total);
    long fd = sys_open(path, O_WRONLY_ | O_CREAT_ | O_TRUNC_, 0666);
    if(fd < 0) die_write_failed(path);
    if(write_all_fd((int)fd, blob, 48) < 0
       || write_all_fd((int)fd, record, 16) < 0){
      sys_close((int)fd); die_write_failed(path);
    }
    sys_close((int)fd);
  } else {
    long fd = sys_open(path, O_RDWR_, 0);
    if(fd < 0) die_write_failed(path);
    unsigned char tb[8];
    wr64le(tb, new_total);
    if(sc3(SYS_lseek, fd, 8, 0) < 0
       || write_all_fd((int)fd, tb, 8) < 0
       || sc3(SYS_lseek, fd, 0, 2) < 0
       || write_all_fd((int)fd, record, 16) < 0){
      sys_close((int)fd); die_write_failed(path);
    }
    sys_close((int)fd);
  }
  hb_reset();
  hb_kv_u("total_len", new_total);
  hb_kv_u("records", e_count + 1);
  hb_kv_u("bag_size", 48 + 16 * (e_count + 1));
  emit_frame(0, 0);
  return 0;
}

// ---- drop ----
static int cmd_drop(const char* path, const char* line_arg){
  i64 line;
  if(!parse_py_int(line_arg, &line) || line < 1){
    eb_reset(); eb_s("bad_argument: line must be an integer"); die_flush();
  }
  open_bag(path, 0, 0);
  resolve_bag();
  long ui = u_find((u64)line);
  if(ui < 0 || !u_present[ui]) die_missing((unsigned __int128)(u64)line, path);
  unsigned char record[16];
  wr64le(record, (u64)line | 0x8000000000000000ULL);
  for(int k = 0; k < 8; k++) record[8 + k] = 0;
  long fd = sys_open(path, O_WRONLY_ | O_APPEND_, 0);
  if(fd < 0) die_write_failed(path);
  if(write_all_fd((int)fd, record, 16) < 0){
    sys_close((int)fd); die_write_failed(path);
  }
  sys_close((int)fd);
  hb_reset();
  hb_kv_u("records", e_count + 1);
  emit_frame(0, 0);
  return 0;
}

// ---- defrag ----
static int wfd_g;
static char wbuf_g[8192];
static u64 wlen_g;
static void w_flush(void){ if(wlen_g){ write_all_fd(wfd_g, (unsigned char*)wbuf_g, wlen_g); wlen_g = 0; } }
static void w_ch(char c){ if(wlen_g == sizeof(wbuf_g)) w_flush(); wbuf_g[wlen_g++] = c; }
static void w_s(const char* s){ while(*s) w_ch(*s++); }
static void w_u(u64 v){ char t[24]; int i=0; if(!v){ w_ch('0'); return; } while(v){ t[i++]='0'+(char)(v%10); v/=10; } while(i) w_ch(t[--i]); }
static void w_u128(unsigned __int128 v){ char b[48]; fmt_u128(v, b); w_s(b); }

static unsigned char gaps_csv[8 * 1024 * 1024];

static int cmd_defrag(const char* path){
  open_bag(path, 0, 0);
  resolve_bag();
  unsigned __int128 gaps_total = nlines_g - (unsigned __int128)present_count_g;
  if(gaps_total > 500000){
    eb_reset(); eb_s("defrag_range_too_large: "); eb_s(path);
    eb_s(" spans "); eb_u128(nlines_g); eb_s(" lines with ");
    eb_u128(gaps_total); eb_s(" gaps; the full gap list is capped at 500000");
    die_flush();
  }
  int settled = 0;
  char digest_hex[65]; digest_hex[0] = 0;
  unsigned char dig[32];
  if(gaps_total == 0){
    logical_sha(dig);
    sha256_hex(dig, digest_hex);
    settled = 1;
  }
  if(settled && generations_g == 0){
    int shape = (((blob_len - 48) % 16) == 0)
                && ((unsigned __int128)((blob_len - 48) / 16) == nlines_g);
    int want_zero = 1;
    for(int k = 0; k < 32; k++) if(want_sha_g[k]){ want_zero = 0; break; }
    if(shape && !want_zero){
      char want_hex[65];
      sha256_hex(want_sha_g, want_hex);
      if(!s_eq(digest_hex, want_hex)){
        eb_reset(); eb_s("digest_mismatch: "); eb_s(path);
        eb_s(" (bag data does not match its header; defrag refuses"
             " to settle it)"); die_flush();
      }
    }
  }
  // gaps csv for the frame content
  u64 csv_n = 0;
  {
    u64 ui = 0;
    int first = 1;
    for(unsigned __int128 n = 1; n <= nlines_g; n++){
      while(ui < u_count && (unsigned __int128)u_line[ui] < n) ui++;
      int present = ui < u_count && (unsigned __int128)u_line[ui] == n
                    && u_present[ui];
      if(!present){
        char nb[48]; fmt_u128(n, nb);
        if(!first && csv_n < sizeof(gaps_csv)) gaps_csv[csv_n++] = ',';
        first = 0;
        for(int k = 0; nb[k] && csv_n < sizeof(gaps_csv); k++)
          gaps_csv[csv_n++] = (unsigned char)nb[k];
      }
      if(n == nlines_g) break;
    }
  }
  // write the fold ledger: <path>.fold.json via tmp + rename
  static char foldpath[4112];
  static char tmppath[4116];
  {
    u64 a = 0;
    while(path[a] && a < sizeof(foldpath) - 12){ foldpath[a] = path[a]; a++; }
    const char* suf = ".fold.json";
    while(*suf) foldpath[a++] = *suf++;
    foldpath[a] = 0;
    u64 b = 0;
    while(foldpath[b]){ tmppath[b] = foldpath[b]; b++; }
    const char* suf2 = ".tmp";
    while(*suf2) tmppath[b++] = *suf2++;
    tmppath[b] = 0;
  }
  long fd = sys_open(tmppath, O_WRONLY_ | O_CREAT_ | O_TRUNC_, 0666);
  if(fd < 0) die_write_failed(path);
  wfd_g = (int)fd; wlen_g = 0;
  w_s("{\"format\": \"lwrap-fold8-1\", \"bag_size\": ");
  w_u(blob_len);
  w_s(", \"total_len\": ");
  w_u(total_len_g);
  w_s(", \"sha256\": ");
  if(settled){ w_ch('"'); w_s(digest_hex); w_ch('"'); }
  else w_s("null");
  w_s(", \"offsets\": [");
  {
    u64 ui = 0;
    for(unsigned __int128 n = 1; n <= nlines_g; n++){
      while(ui < u_count && (unsigned __int128)u_line[ui] < n) ui++;
      int present = ui < u_count && (unsigned __int128)u_line[ui] == n
                    && u_present[ui];
      if(n > 1) w_ch(',');
      if(present) w_u(u_woff[ui]); else w_s("null");
      if(n == nlines_g) break;
    }
  }
  w_s("], \"gaps\": [");
  {
    u64 ui = 0;
    int first = 1;
    for(unsigned __int128 n = 1; n <= nlines_g; n++){
      while(ui < u_count && (unsigned __int128)u_line[ui] < n) ui++;
      int present = ui < u_count && (unsigned __int128)u_line[ui] == n
                    && u_present[ui];
      if(!present){
        if(!first) w_ch(',');
        first = 0;
        w_u128(n);
      }
      if(n == nlines_g) break;
    }
  }
  w_s("], \"generations_folded\": ");
  w_u(generations_g);
  w_s("}");
  w_flush();
  sys_close((int)fd);
  if(sc2(SYS_rename, (long)tmppath, (long)foldpath) < 0)
    die_write_failed(path);
  char bag_hex[65];
  sha256_once(blob, blob_len, bag_hex);
  hb_reset();
  hb_kv_u("bag_size", blob_len);
  hb_kv_s("bag_sha256", bag_hex);
  hb_kv_u("lines_present", present_count_g);
  hb_kv_u("generations_folded", generations_g);
  hb_kv_u("digest_settled", (u64)settled);
  // frame with the gaps csv as content (emitted manually)
  {
    char pre[40]; int pi = 0; u64 h = _hbn; char t[24]; int tn = 0;
    const char* magic = "LWRAPRES1 ";
    while(*magic) pre[pi++] = *magic++;
    if(!h) pre[pi++] = '0';
    else { while(h){ t[tn++] = '0' + (char)(h % 10); h /= 10; } while(tn) pre[pi++] = t[--tn]; }
    pre[pi++] = '\n';
    sys_write(1, pre, (u64)pi);
    if(_hbn) sys_write(1, _hb, _hbn);
    if(csv_n) sys_write(1, gaps_csv, csv_n);
  }
  return 0;
}

// ---- rewind (rollback, append-generation form) ----
static int cmd_rewind(const char* path, const char* cap_arg){
  i64 capv;
  if(!parse_py_int(cap_arg, &capv) || capv < 0){
    eb_reset(); eb_s("bad_argument: max_records must be a "
                     "non-negative integer"); die_flush();
  }
  open_bag(path, 0, 0);
  if((u64)capv > e_count){
    eb_reset(); eb_s("bad_argument: max_records "); eb_u((u64)capv);
    eb_s(" exceeds the bag's "); eb_u(e_count); eb_s(" records");
    die_flush();
  }
  u64 records_before = e_count;
  resolve_bag();
  f_count = u_count;
  for(u64 i = 0; i < u_count; i++){
    f_line[i] = u_line[i];
    f_present[i] = u_present[i];
    for(int k = 0; k < 8; k++) f_wdata[i][k] = u_wdata[i][k];
  }
  e_count = (u64)capv;
  resolve_bag();
  long fd = sys_open(path, O_WRONLY_ | O_APPEND_, 0);
  if(fd < 0) die_write_failed(path);
  u64 restored = 0, dropped = 0;
  for(u64 i = 0; i < f_count; i++){
    u64 line = f_line[i];
    long ui = u_find(line);
    int era_present = ui >= 0 && u_present[ui];
    int now_present = f_present[i];
    unsigned char record[16];
    if(era_present && !now_present){
      wr64le(record, line);
      for(int k = 0; k < 8; k++) record[8 + k] = u_wdata[ui][k];
      if(write_all_fd((int)fd, record, 16) < 0){
        sys_close((int)fd); die_write_failed(path);
      }
      restored++;
    } else if(era_present && now_present){
      int differs = 0;
      for(int k = 0; k < 8; k++)
        if(u_wdata[ui][k] != f_wdata[i][k]) differs = 1;
      if(differs){
        wr64le(record, line);
        for(int k = 0; k < 8; k++) record[8 + k] = u_wdata[ui][k];
        if(write_all_fd((int)fd, record, 16) < 0){
          sys_close((int)fd); die_write_failed(path);
        }
        restored++;
      }
    } else if(!era_present && now_present){
      wr64le(record, line | 0x8000000000000000ULL);
      for(int k = 0; k < 8; k++) record[8 + k] = 0;
      if(write_all_fd((int)fd, record, 16) < 0){
        sys_close((int)fd); die_write_failed(path);
      }
      dropped++;
    }
  }
  sys_close((int)fd);
  hb_reset();
  hb_kv_u("max_records", (u64)capv);
  hb_kv_u("records_before", records_before);
  hb_kv_u("records", records_before + restored + dropped);
  hb_kv_u("restored", restored);
  hb_kv_u("dropped", dropped);
  emit_frame(0, 0);
  return 0;
}

// ---- compact (the physical, put-shaped defrag) ----
static int cmd_compact(const char* path){
  open_bag(path, 0, 0);
  resolve_bag();
  u64 size_before = blob_len;
  u64 records_before = e_count;
  unsigned __int128 gaps_total = nlines_g
                               - (unsigned __int128)present_count_g;
  int settled = gaps_total == 0;
  unsigned char dig[32];
  if(settled) logical_sha(dig);
  u64 new_len = 48;
  for(int k = 0; k < 8; k++) compactbuf[k] = (unsigned char)MAGIC[k];
  wr64le(compactbuf + 8, total_len_g);
  for(int k = 0; k < 32; k++)
    compactbuf[16 + k] = settled ? dig[k] : 0;
  for(u64 i = 0; i < u_count; i++){
    if(!u_present[i]) continue;
    wr64le(compactbuf + new_len, u_line[i]);
    for(int k = 0; k < 8; k++)
      compactbuf[new_len + 8 + k] = u_wdata[i][k];
    new_len += 16;
  }
  static char tmppath[4112];
  static char foldpath[4112];
  {
    u64 a = 0;
    while(path[a] && a < sizeof(tmppath) - 14){ tmppath[a] = path[a]; a++; }
    const char* suf = ".compact.tmp";
    while(*suf) tmppath[a++] = *suf++;
    tmppath[a] = 0;
    u64 b = 0;
    while(path[b] && b < sizeof(foldpath) - 12){ foldpath[b] = path[b]; b++; }
    const char* suf2 = ".fold.json";
    while(*suf2) foldpath[b++] = *suf2++;
    foldpath[b] = 0;
  }
  long fd = sys_open(tmppath, O_WRONLY_ | O_CREAT_ | O_TRUNC_, 0666);
  if(fd < 0) die_write_failed(path);
  if(write_all_fd((int)fd, compactbuf, new_len) < 0){
    sys_close((int)fd); die_write_failed(path);
  }
  sys_close((int)fd);
  if(sc2(SYS_rename, (long)tmppath, (long)path) < 0)
    die_write_failed(path);
  sc1(SYS_unlink, (long)foldpath);
  hb_reset();
  hb_kv_u("bag_size_before", size_before);
  hb_kv_u("bag_size", new_len);
  hb_kv_u("records_before", records_before);
  hb_kv_u("records", present_count_g);
  hb_kv_u("generations_removed", generations_g);
  hb_kv_u("digest_settled", (u64)settled);
  emit_frame(0, 0);
  return 0;
}

int start_main(long* sp){
  int argc = (int)sp[0]; char** argv = (char**)&sp[1];
  if(argc < 3) die("bag8", "usage", "bag8 read|store|drop|defrag ...");
  if(s_eq(argv[1], "read")){
    if(argc < 5) die("bag8", "usage", "bag8 read PATH START END [MAX_RECORDS]");
    return cmd_read(argv[2], argv[3], argv[4],
                    argc >= 6 ? argv[5] : "D");
  }
  if(s_eq(argv[1], "store")){
    if(argc < 4) die("bag8", "usage", "bag8 store PATH LINE < data");
    return cmd_store(argv[2], argv[3]);
  }
  if(s_eq(argv[1], "drop")){
    if(argc < 4) die("bag8", "usage", "bag8 drop PATH LINE");
    return cmd_drop(argv[2], argv[3]);
  }
  if(s_eq(argv[1], "defrag")){
    if(argc < 3) die("bag8", "usage", "bag8 defrag PATH");
    return cmd_defrag(argv[2]);
  }
  if(s_eq(argv[1], "rewind")){
    if(argc < 4) die("bag8", "usage", "bag8 rewind PATH MAX_RECORDS");
    return cmd_rewind(argv[2], argv[3]);
  }
  if(s_eq(argv[1], "compact")){
    if(argc < 3) die("bag8", "usage", "bag8 compact PATH");
    return cmd_compact(argv[2]);
  }
  die("bag8", "unknown subcommand", argv[1]);
  return 1;
}
