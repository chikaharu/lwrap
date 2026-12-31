#!/usr/bin/env python3
"""lsh: a bash-like Link shell.

Prompt, builtins (cd/pwd/echo/ls/cat/head/wc/grep/history/help),
pipes, redirects, &&/||/;, $VAR and ~ expansion, external command
fallback, and <(command) process substitution like chaLM.
"""
import os
import re
import shlex
import subprocess
import sys

HISTORY = []


def expand(text, env):
    text = re.sub(r"\$(\w+)", lambda m: env.get(m.group(1), ""), text)
    return os.path.expanduser(text)


def expand_process_substitution(text, env):
    """<(command args) -> command output, delimiters space/full/newline."""
    out = []
    i = 0
    while i < len(text):
        if text[i:i + 2] == "<(":
            depth = 1
            j = i + 2
            while j < len(text) and depth:
                if text[j] == "(":
                    depth += 1
                elif text[j] == ")":
                    depth -= 1
                j += 1
            inner = text[i + 2:j - 1]
            args = [a for a in re.split(r"[ 　\t\n\r]+", inner.strip()) if a]
            try:
                r = subprocess.run(args, capture_output=True, text=True,
                                   timeout=30, env=env)
                out.append(r.stdout.strip())
            except Exception as e:
                out.append(f"[command_failed:{e}]")
            i = j
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def builtin(argv, env, stdin_text=""):
    """Return (handled, stdout, status)."""
    if not argv:
        return True, "", 0
    cmd, args = argv[0], argv[1:]
    try:
        if cmd == "cd":
            os.chdir(expand(args[0] if args else "~", env))
            env["PWD"] = os.getcwd()
            return True, "", 0
        if cmd == "pwd":
            return True, os.getcwd() + "\n", 0
        if cmd == "echo":
            return True, " ".join(args) + "\n", 0
        if cmd == "ls":
            path = args[0] if args else "."
            names = sorted(os.listdir(path))
            return True, "\n".join(names) + ("\n" if names else ""), 0
        if cmd == "cat":
            if not args:
                return True, stdin_text, 0
            return True, "".join(open(a).read() for a in args), 0
        if cmd == "head":
            n = 10
            files = args
            if args and args[0] == "-n":
                n, files = int(args[1]), args[2:]
            text = stdin_text or "".join(open(a).read() for a in files)
            return True, "".join(text.splitlines(True)[:n]), 0
        if cmd == "wc":
            text = stdin_text or "".join(open(a).read() for a in args)
            return True, (f"{len(text.splitlines())} "
                          f"{len(text.split())} {len(text.encode())}\n"), 0
        if cmd == "grep":
            if not args:
                return True, "", 2
            pat, files = args[0], args[1:]
            text = stdin_text or "".join(open(a).read() for a in files)
            hits = [ln for ln in text.splitlines() if pat in ln]
            return True, "".join(h + "\n" for h in hits), 0 if hits else 1
        if cmd == "history":
            return True, "".join(f"{i + 1} {h}\n"
                                 for i, h in enumerate(HISTORY)), 0
        if cmd == "help":
            return True, ("lsh builtins: cd pwd echo ls cat head wc grep "
                          "history help exit\npipes | redirects > >> < "
                          "&& || ; $VAR ~ <(command)\n"), 0
        if cmd in ("exit", "quit"):
            raise EOFError
    except EOFError:
        raise
    except Exception as e:
        return True, f"lsh: {cmd}: {e}\n", 1
    return False, "", 0


def run_pipeline(text, env):
    """One pipeline with optional redirects. Returns (stdout, status)."""
    redirect_out = None
    append = False
    stdin_text = ""
    m = re.search(r"\s(>>|>)\s*(\S+)\s*$", text)
    if m:
        append = m.group(1) == ">>"
        redirect_out = expand(m.group(2), env)
        text = text[:m.start()]
    m = re.search(r"\s<\s*(\S+)", text)
    if m and "<(" not in text:
        try:
            stdin_text = open(expand(m.group(1), env)).read()
        except Exception as e:
            return f"lsh: {e}\n", 1
        text = text[:m.start()] + text[m.end():]
    segments = [s.strip() for s in text.split("|") if s.strip()]
    current = stdin_text
    status = 0
    for seg in segments:
        argv = shlex.split(expand(seg, env))
        handled, out, status = builtin(argv, env, current)
        if not handled:
            try:
                r = subprocess.run(argv, input=current, capture_output=True,
                                   text=True, timeout=60, env=env)
                out, status = r.stdout + r.stderr, r.returncode
            except FileNotFoundError:
                out, status = f"lsh: {argv[0]}: command not found\n", 127
            except Exception as e:
                out, status = f"lsh: {argv[0]}: {e}\n", 1
        current = out
    if redirect_out:
        with open(redirect_out, "a" if append else "w") as f:
            f.write(current)
        return "", status
    return current, status


def run_line(line, env=None):
    env = env if env is not None else os.environ
    HISTORY.append(line)
    line = expand_process_substitution(line, env)
    status = 0
    output = []
    # split on ; && || keeping operators
    parts = re.split(r"\s*(&&|\|\||;)\s*", line)
    expect = None
    for part in parts:
        if part in ("&&", "||", ";"):
            expect = part
            continue
        if not part.strip():
            continue
        if expect == "&&" and status != 0:
            continue
        if expect == "||" and status == 0:
            continue
        out, status = run_pipeline(part, env)
        output.append(out)
        expect = None
    return "".join(output), status


def main():
    env = dict(os.environ)
    if len(sys.argv) > 2 and sys.argv[1] == "-c":
        out, status = run_line(sys.argv[2], env)
        sys.stdout.write(out)
        return status
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        status = 0
        for line in open(sys.argv[1]):
            if line.strip() and not line.startswith("#"):
                out, status = run_line(line.strip(), env)
                sys.stdout.write(out)
        return status
    while True:
        try:
            line = input("lsh>>>")
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line.strip():
            continue
        try:
            out, _ = run_line(line, env)
            sys.stdout.write(out)
        except EOFError:
            break
    return 0


def selftest():
    env = dict(os.environ)
    assert run_line("echo hello", env)[0] == "hello\n"
    assert run_line("echo hello | wc", env)[0].split() == ["1", "1", "6"]
    assert run_line("echo abc | grep b", env)[0] == "abc\n"
    assert run_line("false || echo fallback", env)[0] == "fallback\n"
    assert run_line("echo a; echo b", env)[0] == "a\nb\n"
    assert run_line("echo <(echo たぬき)", env)[0] == "たぬき\n"
    assert run_line("pwd", env)[0].strip() == os.getcwd()
    print("lsh selftest PASS")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    else:
        sys.exit(main())
