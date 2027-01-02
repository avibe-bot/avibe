// Linux-only lab probe. No SQL text, bind values, paths, IDs or per-event logs.
// Wrap default SQLite VFS and count WAL_WRITE_LOCK, including implicit writes.
#define _GNU_SOURCE
#include <sqlite3.h>
#include <dlfcn.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
#include <stdlib.h>

typedef long long ns;
static ns stamp(int id) { struct timespec t; clock_gettime(id,&t); return t.tv_sec*1000000000LL+t.tv_nsec; }
#define now() stamp(CLOCK_MONOTONIC)
#define cpu() stamp(CLOCK_THREAD_CPUTIME_ID)
typedef struct {ns total, thread, gil, steps, reads, sync, write, select, waits, gets, pages, fsyncs, acquire, ending, op, probes, auth, probe_ns, auth_ns, nested, gc;} sample;
static _Thread_local int observing, operation;
void tag_call(int tag){ operation=tag; }
void tag_observation(int tag){observing=tag;}
static _Thread_local sample tx;
static _Thread_local ns start, used, outer, first, last, step_start;
static _Thread_local int depth, readonly;
static atomic_int active, count, busy, mismatch, seen, long_bound, long_actual, long_reserved;
static atomic_llong pre, during, post, elapsed;
static atomic_llong gc_used, gc_start;
void gc_phase(int begin){
    ns t=now(); if(begin) gc_start=t;
    else {ns a=atomic_exchange(&gc_start,0);if(a) gc_used+=t-a;}
}
static ns gc_clock(ns t){ns a=gc_start;return gc_used+(a && t>a ? t-a:0);}
// Attribute returns without calling Python from SQLite. A cursor's execution
// and its result consumption (until the next statement) have separate tags.
#define SITES 20000
static _Thread_local int site;
static atomic_llong calls[SITES], steps[SITES], txns[SITES], cpu_used[SITES];
void tag_site(int value){ if(value<0 || value>=SITES) abort(); site=value; }
void dump_sites(void){
    for(int i=0;i<SITES;i++) if(calls[i] || steps[i] || txns[i])
        printf("SITE %d %lld %lld %lld %lld\n",i,(ns)calls[i],(ns)steps[i],(ns)txns[i],(ns)cpu_used[i]);
    fflush(stdout);
}
#define MAX 300000
static sample data[MAX];
static sqlite3_vfs copy, *base;
static size_t offset;
typedef struct {sqlite3_io_methods methods; const sqlite3_io_methods *orig;} extra;
static extra *ext(sqlite3_file *f){ return (extra*)((char*)f+offset); }
static int close_file(sqlite3_file *f){ f->pMethods=ext(f)->orig; return f->pMethods->xClose(f); }
static int rd(sqlite3_file *f,void *b,int n,sqlite3_int64 at){
    ns a=start?now():0; int rc=ext(f)->orig->xRead(f,b,n,at);
    if(a){tx.reads+=now()-a;tx.pages++;} return rc;
}
static int wr(sqlite3_file *f,const void *b,int n,sqlite3_int64 at){
    ns a=start?now():0; int rc=ext(f)->orig->xWrite(f,b,n,at);
    if(a) tx.write+=now()-a;
    return rc;
}
static int sy(sqlite3_file *f,int flags){
    ns a=start?now():0; int rc=ext(f)->orig->xSync(f,flags);
    if(a){tx.sync+=now()-a;tx.fsyncs++;} return rc;
}
static void step_part(ns end){
    if(!step_start || !start) return;
    ns n=end-(start>step_start?start:step_start);
    tx.steps+=n; if(readonly) tx.select+=n;
}
static int lock_file(sqlite3_file *f,int off,int n,int flags){
    int rc=ext(f)->orig->xShmLock(f,off,n,flags);
    if(off || !(flags&SQLITE_SHM_EXCLUSIVE) || rc) return rc;
    if(flags&SQLITE_SHM_LOCK){
        if(start) mismatch++;
        start=now();used=cpu();memset(&tx,0,sizeof tx);
        tx.op=operation;tx.ending=site;tx.gc=gc_clock(start);
        if(outer) tx.acquire=start-outer;
    }else if(start){
        last=now(); step_part(last); tx.total=last-start; tx.thread=cpu()-used;
        tx.gc=gc_clock(last)-tx.gc;first=start; start=0;
        if(active){int i=count++; if(i<MAX) data[i]=tx;txns[tx.ending]++;cpu_used[tx.ending]+=tx.thread;}
    }
    return rc;
}
static int open_file(sqlite3_vfs *v,const char *name,sqlite3_file *f,int flags,int *out){
    int rc=base->xOpen(base,name,f,flags,out);
    if(!rc && f->pMethods){
        extra *e=ext(f);e->orig=f->pMethods;e->methods=*f->pMethods;
        e->methods.xClose=close_file;e->methods.xRead=rd;e->methods.xWrite=wr;e->methods.xSync=sy;
        if(e->methods.iVersion>=2 && e->methods.xShmLock) e->methods.xShmLock=lock_file;
        f->pMethods=&e->methods;
    }return rc;
}
int setup_probe(void){
    base=sqlite3_vfs_find(NULL); copy=*base; offset=(base->szOsFile+7)&~7;
    copy.szOsFile=offset+sizeof(extra);copy.xOpen=open_file;copy.zName="timed-unix";
    return sqlite3_vfs_register(&copy,1);
}
// Standalone shared CPython and system SQLite. Re-entering Python after a call
// from _sqlite3 is timed separately from the statement and kernel I/O.
static void (*restore)(void*);
static int (*real_step)(sqlite3_stmt*);
static int (*ensure)(void);
__attribute__((constructor)) static void init(void){
    restore=dlsym(RTLD_NEXT,"PyEval_RestoreThread"); real_step=dlsym(RTLD_NEXT,"sqlite3_step");
    ensure=dlsym(RTLD_NEXT,"PyGILState_Ensure");
    if(!restore || !real_step || !ensure) abort();
}
void PyEval_RestoreThread(void *state){
    if(!start){restore(state);return;}
    ns a=now();restore(state);ns d=now()-a;tx.gil+=d;tx.gets++;
    if(active) calls[site]++;
    if(observing){tx.probes++;tx.probe_ns+=d;}
}
// Counts callbacks (including the authorizer) separately; do not add to
// RestoreThread totals, as the interpreter can invoke one from the other.
int PyGILState_Ensure(void){
    if(!start) return ensure();
    ns prev=tx.gets, a=now();int r=ensure();tx.auth++;tx.auth_ns+=now()-a;tx.nested+=tx.gets-prev;return r;
}
int sqlite3_step(sqlite3_stmt *s){
    if(depth++) {int rc=real_step(s);depth--;return rc;}
    readonly=sqlite3_stmt_readonly(s); outer=step_start=now();int rc=real_step(s);
    if(start){step_part(now());tx.waits++;if(active) steps[site]++;}
    if(active && (rc==SQLITE_BUSY || rc==SQLITE_LOCKED)) busy++;
    depth--;outer=step_start=0;return rc;
}
void census(double since,int reserved){
    ns end=now(), a=since*1e9;
    if(active && a>0 && end-a>1000000000LL){
        long_bound++; long_reserved+=reserved; elapsed+=end-a;
        if(last>=a && first<=last){
            ns b=first<a?a:first;pre+=b-a;during+=last-b;post+=end-last;seen++;
            if(last-first>1000000000LL) long_actual++;
        }
    }
}
void begin_probe(void){active=1;}
void dump_probe(const char *file){
    active=0;
    fprintf(stdout,"CENSUS windows_over_1s=%d explicit=%d matched=%d true_over_1s=%d total_ms=%.2f pre_ms=%.2f held_ms=%.2f post_ms=%.2f busy_results=%d unmatched_nested=%d\n",long_bound,long_reserved,seen,long_actual,elapsed/1e6,pre/1e6,during/1e6,post/1e6,busy,mismatch);
    if(count>=MAX || !count) abort();
    FILE *out=fopen(file,"wb");if(!out) abort();fwrite(data,sizeof(sample),count,out);fclose(out);fflush(stdout);
}
