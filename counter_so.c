/* A .so that carries its own counter. No driver description:
   the generic driver only needs these three symbols. */
#include <string.h>
static long counter;
static char data[65536];
long cc_counter(void){ return counter; }
long cc_store(const char *src, long n){
    if(n>65535) n=65535;
    memcpy(data,src,n); data[n]=0;
    return ++counter;
}
const char *cc_load(long want, long *out_counter){
    *out_counter=counter;
    if(want>=0 && want!=counter) return 0; /* stale counter */
    return data;
}
