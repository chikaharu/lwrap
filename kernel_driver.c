#include <stdio.h>
#include <dlfcn.h>
#include <time.h>
typedef long (*counter_fn)(void);
typedef long (*bytes_fn)(void);
typedef const unsigned char *(*load_fn)(long,long*);
typedef const char *(*dispatch_fn)(const char*,long*);
int main(int argc,char**argv){
    void *h=dlopen(argv[1],RTLD_NOW);
    if(!h){ fprintf(stderr,"residual dlopen-failed %s\n",dlerror()); return 1; }
    counter_fn cc=(counter_fn)dlsym(h,"cc_counter");
    bytes_fn kb=(bytes_fn)dlsym(h,"kernel_bytes");
    load_fn kl=(load_fn)dlsym(h,"kernel_load");
    dispatch_fn kd=(dispatch_fn)dlsym(h,"kernel_dispatch");
    if(!cc||!kb||!kl||!kd){ fprintf(stderr,"residual counter-protocol-missing\n"); return 1; }
    long oc; const unsigned char *k=kl(-1,&oc);
    printf("kernel bytes=%ld header=%.5s counter=%ld\n",kb(),k,oc);
    const char *words[]={"cd","pipe","vmem-store","ipc-pipe","kernel-run","banana"};
    for(int i=0;i<6;i++){ const char *s=kd(words[i],&oc);
        printf("%s -> %s counter=%ld\n",words[i],s?s:"residual unknown-word",oc); }
    struct timespec a,b; clock_gettime(CLOCK_MONOTONIC,&a);
    for(int i=0;i<100000;i++) kd("pipe",&oc);
    clock_gettime(CLOCK_MONOTONIC,&b);
    double ms=(b.tv_sec-a.tv_sec)*1e3+(b.tv_nsec-a.tv_nsec)/1e6;
    printf("dispatch: %.4f ms/call counter=%ld\n",ms/100000,cc());
    return 0;
}
