/* Shared virtual memory: address + counter partial updates
   across processes, no socket. Placement updates on clock
   cycle (generation). Rankop non-expanded: data stays still,
   only sigma (address+generation+nu) moves. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/wait.h>
#include <unistd.h>
#include <time.h>
typedef struct { volatile long counter; volatile long clock;
                 char addr[64]; char data[10000]; } Cell;
int main(void){
    Cell *c=mmap(NULL,sizeof(Cell),PROT_READ|PROT_WRITE,
                 MAP_SHARED|MAP_ANONYMOUS,-1,0);
    c->counter=0; c->clock=0;
    pid_t pid=fork();
    if(pid==0){ /* writer process: partial update addr+counter */
        for(int i=0;i<100000;i++){
            strcpy(c->addr,"note");
            memset(c->data,'x',10000);
            __sync_synchronize();
            c->counter++; c->clock++;
        }
        _exit(0);
    }
    struct timespec a,b; clock_gettime(CLOCK_MONOTONIC,&a);
    long seen=0;
    while(seen<100000){
        long k=c->counter;
        if(k!=seen){ seen=k; /* load by counter, data still */ }
    }
    clock_gettime(CLOCK_MONOTONIC,&b);
    waitpid(pid,NULL,0);
    double ms=(b.tv_sec-a.tv_sec)*1e3+(b.tv_nsec-a.tv_nsec)/1e6;
    printf("shm partial update 10000B: %.4f ms/call counter=%ld clock=%ld\n",
           ms/100000,c->counter,c->clock);
    return 0;
}
