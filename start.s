    .text
    .globl _start
_start:
    xor %rbp,%rbp
    pop %rdi
    mov %rsp,%rsi
    and $-16,%rsp
    call main
    mov %eax,%edi
    mov $60,%eax
    syscall
