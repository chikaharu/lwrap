/* lsh engine: executes the edge program in lsh.lnke / lsh.blnk.
   Bash-like: builtins, pipes, redirects, &&/||/;, $VAR, ~,
   <(command) process substitution, external fallback.
   Single static ELF, no interpreter needed in the room. */
#define _POSIX_C_SOURCE 200809L
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <fcntl.h>
#include <dirent.h>
#include <ctype.h>
#include <sys/wait.h>
#include <sys/stat.h>

static char *history[512]; static int nhist;
static int last_status;

static char *xstrdup(const char *s){ char *p=strdup(s?s:""); if(!p)exit(1); return p; }

/* expand $VAR and leading ~ in a token (in place via new string) */
static char *expand(const char *s){
    size_t cap=strlen(s)*2+256, n=0; char *out=malloc(cap);
    for(size_t i=0;s[i];i++){
        if(s[i]=='$' && (isalnum((unsigned char)s[i+1])||s[i+1]=='_')){
            char name[128]; size_t j=0;
            while((isalnum((unsigned char)s[i+1])||s[i+1]=='_')&&j<127) name[j++]=s[++i];
            name[j]=0; const char *v=getenv(name); if(!v)v="";
            size_t vl=strlen(v); while(n+vl+1>cap){cap*=2;out=realloc(out,cap);}
            memcpy(out+n,v,vl); n+=vl;
        } else if(s[i]=='~' && i==0 && (s[1]=='/'||!s[1])){
            const char *v=getenv("HOME"); if(!v)v="";
            size_t vl=strlen(v); while(n+vl+1>cap){cap*=2;out=realloc(out,cap);}
            memcpy(out+n,v,vl); n+=vl;
        } else { if(n+2>cap){cap*=2;out=realloc(out,cap);} out[n++]=s[i]; }
    }
    out[n]=0; return out;
}

static int run_line(char *line);

/* <(command) -> captured stdout, trimmed */
static char *expand_procsub(char *s){
    char *p=strstr(s,"<("); if(!p) return s;
    int depth=1; char *q=p+2;
    while(*q&&depth){ if(*q=='(')depth++; else if(*q==')')depth--; if(depth)q++; }
    if(!*q) return s;
    char *inner=strndup(p+2,q-(p+2));
    int fds[2]; pipe(fds);
    pid_t pid=fork();
    if(pid==0){ dup2(fds[1],1); close(fds[0]); close(fds[1]);
        /* run inner as a line, output to pipe */
        run_line(inner); _exit(last_status); }
    close(fds[1]);
    size_t cap=4096,n=0; char *buf=malloc(cap); ssize_t r;
    while((r=read(fds[0],buf+n,cap-n-1))>0){ n+=r; if(n+1>=cap){cap*=2;buf=realloc(buf,cap);} }
    close(fds[0]); int st; waitpid(pid,&st,0);
    while(n&&(buf[n-1]=='\n'||buf[n-1]==' '||buf[n-1]=='\t')) n--;
    buf[n]=0;
    size_t pre=p-s, post=strlen(q+1);
    char *out=malloc(pre+n+post+1);
    memcpy(out,s,pre); memcpy(out+pre,buf,n); memcpy(out+pre+n,q+1,post+1);
    free(inner); free(buf); free(s);
    return expand_procsub(out);
}

/* split into argv honoring single/double quotes; returns count */
static int split_argv(char *s, char **argv, int max){
    int n=0; char *p=s;
    while(*p && n<max-1){
        while(*p==' '||*p=='\t') p++;
        if(!*p) break;
        char *tok=malloc(strlen(p)+1); size_t t=0;
        while(*p && *p!=' ' && *p!='\t'){
            if(*p=='\''||*p=='"'){ char qc=*p++;
                while(*p&&*p!=qc) tok[t++]=*p++;
                if(*p) p++;
            } else tok[t++]=*p++;
        }
        tok[t]=0; argv[n++]=expand(tok); free(tok);
    }
    argv[n]=NULL; return n;
}

static int cmp_str(const void *a,const void *b){
    return strcmp(*(char*const*)a,*(char*const*)b); }

static void cat_file(FILE *f){ char buf[8192]; size_t r;
    while((r=fread(buf,1,sizeof buf,f))>0) fwrite(buf,1,r,stdout); }

/* builtin: returns status, or -1 if not a builtin */
static int builtin(int argc, char **argv){
    const char *c=argv[0];
    if(!strcmp(c,"cd")){ const char *d=argc>1?argv[1]:getenv("HOME");
        if(!d||chdir(d)) { fprintf(stderr,"cd: %s: no such directory\n",d?d:""); return 1; }
        char cwd[4096]; if(getcwd(cwd,sizeof cwd)) setenv("PWD",cwd,1); return 0; }
    if(!strcmp(c,"pwd")){ char cwd[4096];
        if(getcwd(cwd,sizeof cwd)) printf("%s\n",cwd); return 0; }
    if(!strcmp(c,"echo")){ for(int i=1;i<argc;i++) printf("%s%s",i>1?" ":"",argv[i]);
        printf("\n"); return 0; }
    if(!strcmp(c,"ls")){ const char *d=argc>1?argv[1]:".";
        DIR *dir=opendir(d); if(!dir){ fprintf(stderr,"ls: %s: no such directory\n",d); return 1; }
        char **names=NULL; size_t n=0,cap=0; struct dirent *e;
        while((e=readdir(dir))){ if(e->d_name[0]=='.') continue;
            if(n==cap){cap=cap?cap*2:64;names=realloc(names,cap*sizeof(char*));}
            names[n++]=xstrdup(e->d_name); }
        closedir(dir); qsort(names,n,sizeof(char*),cmp_str);
        for(size_t i=0;i<n;i++){ printf("%s\n",names[i]); free(names[i]); }
        free(names); return 0; }
    if(!strcmp(c,"cat")){ if(argc<2){ cat_file(stdin); return 0; }
        int st=0; for(int i=1;i<argc;i++){ FILE *f=fopen(argv[i],"r");
            if(!f){ fprintf(stderr,"cat: %s: no such file\n",argv[i]); st=1; continue; }
            cat_file(f); fclose(f); } return st; }
    if(!strcmp(c,"head")){ int n=10,i=1;
        if(argc>2&&!strcmp(argv[1],"-n")){ n=atoi(argv[2]); i=3; }
        FILE *f=stdin; if(i<argc){ f=fopen(argv[i],"r");
            if(!f){ fprintf(stderr,"head: %s: no such file\n",argv[i]); return 1; } }
        char *line=NULL; size_t cap=0;
        for(int k=0;k<n&&getline(&line,&cap,f)>=0;k++) fputs(line,stdout);
        free(line); if(f!=stdin)fclose(f); return 0; }
    if(!strcmp(c,"wc")){ FILE *f=stdin;
        if(argc>1){ f=fopen(argv[1],"r");
            if(!f){ fprintf(stderr,"wc: %s: no such file\n",argv[1]); return 1; } }
        long lines=0,words=0,bytes=0; int ch,inw=0;
        while((ch=fgetc(f))!=EOF){ bytes++; if(ch=='\n')lines++;
            if(isspace(ch)) inw=0; else if(!inw){inw=1;words++;} }
        if(f!=stdin)fclose(f);
        printf("%ld %ld %ld\n",lines,words,bytes); return 0; }
    if(!strcmp(c,"grep")){ if(argc<2) return 2;
        FILE *f=stdin; if(argc>2){ f=fopen(argv[2],"r");
            if(!f){ fprintf(stderr,"grep: %s: no such file\n",argv[2]); return 2; } }
        char *line=NULL; size_t cap=0; int found=0;
        while(getline(&line,&cap,f)>=0)
            if(strstr(line,argv[1])){ fputs(line,stdout); found=1; }
        free(line); if(f!=stdin)fclose(f); return found?0:1; }
    if(!strcmp(c,"history")){ for(int i=0;i<nhist;i++) printf("%d %s\n",i+1,history[i]); return 0; }
    if(!strcmp(c,"help")){ printf("lsh builtins: cd pwd echo ls cat head wc grep history help exit true false\n"
        "operators: | > >> < && || ; $VAR ~ <(command)\n"); return 0; }
    if(!strcmp(c,"exit")){ exit(argc>1?atoi(argv[1]):last_status); }
    if(!strcmp(c,"true")) return 0;
    if(!strcmp(c,"false")) return 1;
    return -1;
}

/* one pipeline stage list, already split on | ; redirects handled */
static int run_stage(char *s){
    /* redirects: > >> < (simple, last wins) */
    char *redir_out=NULL,*redir_in=NULL; int append=0;
    for(char *p=s;*p;p++){
        if(*p=='>'){ append=(p[1]=='>'); *p=0; p+=append?2:1;
            while(*p==' ')p++; redir_out=p;
            while(*p&&*p!=' '&&*p!='\t')p++; if(*p)*p=0; break; }
        if(*p=='<'&&p[1]!='('){ *p=0; p++;
            while(*p==' ')p++; redir_in=p;
            while(*p&&*p!=' '&&*p!='\t')p++; if(*p)*p=0; break; }
    }
    char *argv[128]; int argc=split_argv(s,argv,128);
    if(!argc) return 0;
    int saved_out=-1,saved_in=-1;
    if(redir_out){ char *f=expand(redir_out);
        int fd=open(f,O_WRONLY|O_CREAT|(append?O_APPEND:O_TRUNC),0644);
        if(fd<0){ fprintf(stderr,"lsh: %s: cannot open\n",f); return 1; }
        saved_out=dup(1); dup2(fd,1); close(fd); free(f); }
    if(redir_in){ char *f=expand(redir_in);
        int fd=open(f,O_RDONLY);
        if(fd<0){ fprintf(stderr,"lsh: %s: no such file\n",f); return 1; }
        saved_in=dup(0); dup2(fd,0); close(fd); free(f); }
    int st=builtin(argc,argv);
    if(st<0){ /* external fallback */
        pid_t pid=fork();
        if(pid==0){ execvp(argv[0],argv);
            fprintf(stderr,"lsh: %s: command not found\n",argv[0]); _exit(127); }
        int ws; waitpid(pid,&ws,0);
        st=WIFEXITED(ws)?WEXITSTATUS(ws):1;
    }
    fflush(stdout);
    if(saved_out>=0){ dup2(saved_out,1); close(saved_out); }
    if(saved_in>=0){ dup2(saved_in,0); close(saved_in); }
    for(int i=0;i<argc;i++) free(argv[i]);
    return st;
}

static int run_pipeline(char *s){
    /* split on | not inside quotes (simple) */
    char *stages[32]; int n=0; char *start=s; int q=0;
    for(char *p=s;*p;p++){
        if(*p=='\''||*p=='"') q=!q;
        else if(*p=='|'&&!q&&p[1]!='|'&&n<31){ *p=0; stages[n++]=start; start=p+1; }
    }
    stages[n++]=start;
    if(n==1) return run_stage(stages[0]);
    int prev_read=-1, st=0; pid_t pids[32];
    for(int i=0;i<n;i++){
        int fds[2]; if(i<n-1) pipe(fds);
        pid_t pid=fork();
        if(pid==0){
            if(prev_read>=0){ dup2(prev_read,0); close(prev_read); }
            if(i<n-1){ dup2(fds[1],1); close(fds[0]); close(fds[1]); }
            _exit(run_stage(stages[i]));
        }
        pids[i]=pid;
        if(prev_read>=0) close(prev_read);
        if(i<n-1){ close(fds[1]); prev_read=fds[0]; }
    }
    for(int i=0;i<n;i++){ int ws; waitpid(pids[i],&ws,0);
        if(i==n-1) st=WIFEXITED(ws)?WEXITSTATUS(ws):1; }
    return st;
}

static int run_line(char *line){
    char *s=expand_procsub(xstrdup(line));
    /* split on ; && || keeping operators */
    int expect=0; /* 0 always, 1 &&, 2 || */
    char *p=s;
    while(1){
        char *start=p; int q=0; char *op=NULL; int oplen=0,next_expect=0;
        for(char *t=p;*t;t++){
            if(*t=='\''||*t=='"') q=!q;
            if(q) continue;
            if(*t==';'){ op=t; oplen=1; next_expect=0; break; }
            if(t[0]=='&'&&t[1]=='&'){ op=t; oplen=2; next_expect=1; break; }
            if(t[0]=='|'&&t[1]=='|'){ op=t; oplen=2; next_expect=2; break; }
        }
        if(op) *op=0;
        /* trim */
        while(*start==' '||*start=='\t') start++;
        if(*start){
            if(expect==0||(expect==1&&last_status==0)||(expect==2&&last_status!=0))
                last_status=run_pipeline(start);
        }
        if(!op) break;
        expect=next_expect; p=op+oplen;
    }
    free(s);
    return last_status;
}

int main(int argc, char **argv){
    if(argc>2&&!strcmp(argv[1],"-c")) return run_line(argv[2]);
    if(argc>1&&argv[1][0]!='-'){
        FILE *f=fopen(argv[1],"r"); if(!f) return 1;
        char *line=NULL; size_t cap=0;
        while(getline(&line,&cap,f)>=0){
            line[strcspn(line,"\n")]=0;
            if(line[0]&&line[0]!='#') run_line(line);
        }
        free(line); fclose(f); return last_status;
    }
    char *line=NULL; size_t cap=0;
    while(1){
        fputs("lsh>>>",stdout); fflush(stdout);
        if(getline(&line,&cap,stdin)<0){ putchar('\n'); break; }
        line[strcspn(line,"\n")]=0;
        if(!line[0]) continue;
        if(nhist<512) history[nhist++]=xstrdup(line);
        run_line(line);
    }
    free(line); return 0;
}
