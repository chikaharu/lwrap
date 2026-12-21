// lcarry - the lwrap_read semantics as a resident: read a
// line-carry file ("N<TAB>text" records, physical order free) by
// line-number coordinates. Refusals keep the current names:
// not_line_carry_format / duplicate_line_number /
// missing_line_number / file_too_large / file_not_found.
// Args: PATH START END, where START/END are "D" (use the Python
// `or` default: 1 for start, the largest number for end) or the
// raw argument rendered as a string.
#include "resident.h"

#define CAP 262144
#define MAXREC 131080
static unsigned char buf[CAP];
static u64 rec_n[MAXREC];
static u32 rec_off[MAXREC];
static u32 rec_len[MAXREC];
static u32 order[MAXREC];      // indices sorted by (n, physical)
static u64 srt_n[MAXREC];
static u32 srt_off[MAXREC];
static u32 srt_len[MAXREC];

static int cmp_u32(const u32* idx, u32 a, u32 b){
  if(rec_n[a] != rec_n[b]) return rec_n[a] < rec_n[b] ? -1 : 1;
  return a < b ? -1 : (a > b ? 1 : 0);
}
static void isort(u32* idx, u64 n){
  // insertion sort is too slow for 131k; use simple quicksort
  // (iterative with explicit stack) on the index array.
  static u32 stack[64 * 2];
  int sp = 0;
  stack[sp++] = 0; stack[sp++] = (u32)(n ? n - 1 : 0);
  if(n == 0) return;
  while(sp > 0){
    u32 hi = stack[--sp]; u32 lo = stack[--sp];
    if(lo >= hi) continue;
    u32 pivot = idx[(lo + hi) / 2];
    u32 i = lo, j = hi;
    while(i <= j){
      while(cmp_u32(idx, idx[i], pivot) < 0) i++;
      while(cmp_u32(idx, idx[j], pivot) > 0) j--;
      if(i <= j){ u32 t = idx[i]; idx[i] = idx[j]; idx[j] = t; i++; if(j) j--; else break; }
    }
    if(lo < j){ stack[sp++] = lo; stack[sp++] = j; }
    if(i < hi){ stack[sp++] = i; stack[sp++] = hi; }
  }
}

static unsigned __int128 u128_divmod10(unsigned __int128 v, u32* rem){
  unsigned __int128 q = 0; unsigned __int128 r = 0;
  for(int i = 127; i >= 0; i--){
    r = (r << 1) | (unsigned __int128)((v >> i) & 1);
    if(r >= 10){ r -= 10; q |= (unsigned __int128)1 << i; }
  }
  *rem = (u32)r; return q;
}
static void hb_u128(unsigned __int128 v){
  char t[48]; int i = 0;
  if(!v){ hb_ch('0'); return; }
  while(v){ u32 r; v = u128_divmod10(v, &r); t[i++] = '0' + (char)r; }
  while(i) hb_ch(t[--i]);
}

int start_main(long* sp){
  int argc = (int)sp[0]; char** argv = (char**)&sp[1];
  if(argc < 4) die("lcarry", "usage", "lcarry PATH START END");
  const char* path = argv[1];
  struct kstat st; int flink = 0;
  int rc = walk_path(path, &st, &flink);
  if(rc == 2 || flink) die_escapes(path);
  if(rc == 1) die_not_found(path);
  if(xstat(path, &st) < 0) die_not_found(path);
  if(M_ISDIR(st.mode)){
    eb_reset(); eb_s("not_a_file: "); eb_s(path);
    eb_s(" is a directory"); die_flush();
  }
  if(st.size > CAP){
    eb_reset(); eb_s("file_too_large: "); eb_s(path); eb_s(" is ");
    eb_i(st.size); eb_s(" bytes (cap 262144)"); die_flush();
  }
  long fd = sys_open(path, O_RDONLY_, 0);
  if(fd < 0) die_not_found(path);
  u64 total = 0;
  long rr = read_all((int)fd, buf, CAP, &total);
  sys_close((int)fd);
  if(rr < 0){
    eb_reset(); eb_s("file_too_large: "); eb_s(path); eb_s(" is ");
    eb_u(total); eb_s(" bytes (cap 262144)"); die_flush();
  }
  if(!utf8_valid(buf, total)){
    eb_reset(); eb_s("not_line_carry_format: "); eb_s(path);
    eb_s(" is not UTF-8 text"); die_flush();
  }
  // Split into physical lines (Python str.split("\n") semantics:
  // a trailing empty piece is dropped).
  u64 m = 0;
  long fmt_err_line = -1;
  u64 seg_start = 0;
  u64 nseg = 0;
  for(u64 i = 0; i <= total; i++){
    if(i == total || buf[i] == '\n'){
      int is_last_piece = (i == total);
      int droppable = is_last_piece && (i == seg_start)
                      && (total == 0 || buf[total - 1] == '\n');
      if(!droppable){
        nseg++;
        // parse one physical line [seg_start, i)
        u64 tab = seg_start;
        while(tab < i && buf[tab] != '\t') tab++;
        int bad = 0;
        u64 nval = 0;
        if(tab == i) bad = 1;
        else {
          if(tab == seg_start) bad = 1;
          else {
            for(u64 k = seg_start; k < tab; k++){
              if(buf[k] < '0' || buf[k] > '9'){ bad = 1; break; }
              u64 d = (u64)(buf[k] - '0');
              if(nval > (0xffffffffffffffffULL - d) / 10) nval = 0xffffffffffffffffULL;
              else nval = nval * 10 + d;
            }
          }
        }
        if(bad){ fmt_err_line = (long)nseg; break; }
        if(m < MAXREC){
          rec_n[m] = nval;
          rec_off[m] = (u32)(tab + 1);
          rec_len[m] = (u32)(i - (tab + 1));
          m++;
        }
      }
      seg_start = i + 1;
    }
  }
  (void)nseg;
  // Duplicate detection among the records parsed so far: the
  // winner is the duplicate whose second occurrence comes first
  // physically (the Python loop reports in physical order).
  u64 dup_n = 0; long dup_second = -1;
  if(m > 0){
    for(u64 i = 0; i < m; i++) order[i] = (u32)i;
    isort(order, m);
    u64 i = 0;
    while(i < m){
      u64 j = i;
      while(j + 1 < m && rec_n[order[j + 1]] == rec_n[order[i]]) j++;
      if(j > i){
        long second = (long)order[i + 1];
        if(dup_second < 0 || second < dup_second){
          dup_second = second; dup_n = rec_n[order[i]];
        }
      }
      i = j + 1;
    }
  }
  // The Python loop raises in physical order: the format error
  // is on 1-based line fmt_err_line; the duplicate fires on
  // 1-based line dup_second+1. The earlier line wins.
  long dup_line = dup_second >= 0 ? dup_second + 1 : -1;
  if(fmt_err_line > 0 && (dup_line < 0 || fmt_err_line < dup_line)){
    eb_reset(); eb_s("not_line_carry_format: physical line ");
    eb_i(fmt_err_line); eb_s(" of "); eb_s(path);
    eb_s(" has no line-number header"); die_flush();
  }
  if(dup_line > 0){
    eb_reset(); eb_s("duplicate_line_number: "); eb_u(dup_n);
    eb_s(" (in "); eb_s(path); eb_s(")"); die_flush();
  }
  if(fmt_err_line > 0){
    eb_reset(); eb_s("not_line_carry_format: physical line ");
    eb_i(fmt_err_line); eb_s(" of "); eb_s(path);
    eb_s(" has no line-number header"); die_flush();
  }
  if(m == 0){
    eb_reset(); eb_s("not_line_carry_format: "); eb_s(path);
    eb_s(" has no records"); die_flush();
  }
  for(u64 i = 0; i < m; i++){
    srt_n[i] = rec_n[order[i]];
    srt_off[i] = rec_off[order[i]];
    srt_len[i] = rec_len[order[i]];
  }
  u64 nmin = srt_n[0], nmax = srt_n[m - 1];
  unsigned __int128 gap_count = (unsigned __int128)(nmax - nmin + 1) - m;
  u64 gaps50[50]; int ngaps = 0;
  {
    u64 expected = nmin;
    for(u64 i = 0; i < m && ngaps < 50; i++){
      while(expected < srt_n[i] && ngaps < 50) gaps50[ngaps++] = expected++;
      if(expected == srt_n[i]) expected++;
    }
  }
  // start/end come after the record checks, as in the Python flow.
  i64 start, end;
  if(s_eq(argv[2], "D")) start = 1;
  else if(!parse_py_int(argv[2], &start)){
    eb_reset(); eb_s("bad_argument: start/end must be integers"); die_flush();
  }
  if(s_eq(argv[3], "D")) end = (i64)nmax;
  else if(!parse_py_int(argv[3], &end)){
    eb_reset(); eb_s("bad_argument: start/end must be integers"); die_flush();
  }
  if(start < 1 || end < start){
    eb_reset(); eb_s("bad_argument: range ["); eb_i(start);
    eb_s(", "); eb_i(end); eb_s("]"); die_flush();
  }
  // missing scan
  for(i64 n = start; n <= end; n++){
    u64 lo = 0, hi = m;
    int found = 0;
    while(lo < hi){
      u64 mid = (lo + hi) / 2;
      if(srt_n[mid] == (u64)n){ found = 1; break; }
      if(srt_n[mid] < (u64)n) lo = mid + 1; else hi = mid;
    }
    if(!found){
      eb_reset(); eb_s("missing_line_number: "); eb_i(n);
      eb_s(" (in "); eb_s(path); eb_s(")"); die_flush();
    }
    if(n == end) break;
  }
  hb_reset();
  hb_kv_u("records", m);
  hb_kv_u("number_min", nmin);
  hb_kv_u("number_max", nmax);
  hb_s("gap_count="); hb_u128(gap_count); hb_ch('\n');
  hb_s("gaps=");
  for(int i = 0; i < ngaps; i++){ if(i) hb_ch(','); hb_u(gaps50[i]); }
  hb_ch('\n');
  hb_kv_i("start", start);
  hb_kv_i("end", end);
  // content: bodies in number order, each followed by "\n"
  // (emitted directly after the frame header)
  {
    // emit frame manually: header is ready; content is streamed.
    char pre[40]; int pi = 0; u64 h = _hbn; char t[24]; int tn = 0;
    const char* magic = "LWRAPRES1 ";
    while(*magic) pre[pi++] = *magic++;
    if(!h) pre[pi++] = '0';
    else { while(h){ t[tn++] = '0' + (char)(h % 10); h /= 10; } while(tn) pre[pi++] = t[--tn]; }
    pre[pi++] = '\n';
    sys_write(1, pre, (u64)pi);
    if(_hbn) sys_write(1, _hb, _hbn);
    // merge-walk the sorted records across [start, end]
    u64 idx = 0;
    while(idx < m && srt_n[idx] < (u64)start) idx++;
    for(i64 n = start; n <= end; n++){
      while(idx < m && srt_n[idx] < (u64)n) idx++;
      if(idx < m && srt_n[idx] == (u64)n){
        sys_write(1, buf + srt_off[idx], srt_len[idx]);
        sys_write(1, "\n", 1);
      }
      if(n == end) break;
    }
  }
  return 0;
}
