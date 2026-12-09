"""Which paths a shell command writes to, and whether it runs state-changing git.

A heuristic for the SUSPICIOUS_COMMAND flag, not a sandbox: it reads redirect targets and the arguments that
commands such as rm and cp write to, so that paths which are only read never count."""
from __future__ import annotations

import os
import re

_OPERATORS = ("&>>", "<<<", "<<-", "&>", ">>", "<<", ">|", ">&", "<&", "<>", "&&", "||", ";;",
              ";", "|", "&", "(", ")", "<", ">", "\n", "`")
_OPERATOR_STARTS = frozenset(op[0] for op in _OPERATORS)
_WRITE_REDIRECTS = (">", ">>", ">|", "&>", "&>>", "<>", ">&")
_SEPARATORS = ("&&", "||", ";;", ";", "|", "&", "(", ")", "\n", "`")

_GIT_STATE = frozenset(("push", "pull", "commit", "reset", "checkout", "switch", "rebase", "merge", "stash",
                        "clean", "branch", "tag", "worktree", "remote", "config"))
_GIT_OPTIONS_WITH_VALUE = ("-C", "-c", "--git-dir", "--work-tree", "--namespace")
_SHELLS = ("bash", "sh", "zsh", "dash")
_KEYWORDS = ("if", "then", "else", "elif", "while", "until", "do", "!", "{", "}")
_WRAPPERS = ("sudo", "env", "nice", "ionice", "nohup", "command", "exec", "time", "timeout", "stdbuf",
             "setsid", "xargs")
_WRAPPER_OPTIONS_WITH_VALUE = ("-u", "-g", "-I", "-s", "-k")
_WRITES_ALL = ("rm", "rmdir", "mkdir", "touch", "tee", "truncate", "shred", "chmod", "chown", "chgrp", "mv")
_WRITES_LAST = ("cp", "ln", "install")
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*\+?=")
_NUMBER = re.compile(r"\d+(\.\d+)?[smhd]?")
_MAX_DEPTH = 4


class _Segment:
    def __init__(self) -> None:
        self.words: list[str] = []
        self.writes: list[str] = []          # redirect targets
        self.heredocs: list[str] = []


def _scan(cmd: str) -> list[_Segment]:
    """Split a command line into simple commands. Raises ValueError on an unterminated quote."""
    segments = [_Segment()]
    word: list[str] | None = None
    redirect = ""                            # the redirect operator still waiting for its target
    pending: list[tuple[_Segment, str]] = []  # heredocs whose bodies start after the next newline
    i, n = 0, len(cmd)

    def end_word() -> None:
        nonlocal word, redirect
        if word is None:
            return
        text, word = "".join(word), None
        seg = segments[-1]
        if not redirect:
            seg.words.append(text)
            return
        if redirect in ("<<", "<<-"):
            pending.append((seg, text))
        elif redirect in _WRITE_REDIRECTS and not (redirect == ">&" and (text.isdigit() or text == "-")):
            seg.writes.append(text)
        redirect = ""

    def add(text: str) -> None:
        nonlocal word
        if word is None:
            word = []
        word.append(text)

    while i < n:
        char = cmd[i]
        if char in " \t\r":
            end_word()
            i += 1
        elif char == "\\":
            if i + 1 < n and cmd[i + 1] != "\n":
                add(cmd[i + 1])
            i += 2
        elif char == "'":
            end = cmd.find("'", i + 1)
            if end < 0:
                raise ValueError("unterminated quote")
            add(cmd[i + 1:end])
            i = end + 1
        elif char == '"':
            i += 1
            add("")
            while i < n and cmd[i] != '"':
                if cmd[i] == "\\" and i + 1 < n and cmd[i + 1] in '"\\$`':
                    i += 1
                add(cmd[i])
                i += 1
            if i >= n:
                raise ValueError("unterminated quote")
            i += 1
        elif char == "#" and word is None:
            end = cmd.find("\n", i)
            i = n if end < 0 else end
        elif char in _OPERATOR_STARTS:
            operator = next(op for op in _OPERATORS if cmd.startswith(op, i))
            if word is not None and operator[0] in "<>" and "".join(word).isdigit():
                word = None                  # the fd number of `2>file`
            end_word()
            i += len(operator)
            if operator in _SEPARATORS:
                redirect = ""
                segments.append(_Segment())
            else:
                redirect = operator
            if operator == "\n":
                for seg, delimiter in pending:
                    body: list[str] = []
                    while i < n:
                        end = cmd.find("\n", i)
                        end = n if end < 0 else end
                        line, i = cmd[i:end], end + 1
                        if line.strip() == delimiter:
                            break
                        body.append(line)
                    seg.heredocs.append("\n".join(body))
                pending.clear()
        else:
            add(char)
            i += 1
    end_word()
    return segments


def _git_changes(sub: str, args: list[str]) -> bool:
    """False for the listing forms of subcommands that can also change state."""
    if sub not in _GIT_STATE:
        return False
    first = args[0] if args else ""
    if sub == "tag":
        return bool(args) and first not in ("-l", "--list")
    if sub == "branch":
        return bool(args) and first != "--list" and not all(
            a in ("-a", "-r", "-v", "-vv", "--all", "--remotes", "--show-current") for a in args)
    if sub == "remote":
        return first not in ("", "-v", "--verbose", "show", "get-url")
    if sub == "config":
        return not any(a in ("-l", "--list", "--get", "--get-all", "--get-regexp") for a in args)
    if sub == "worktree":
        return first != "list"
    if sub == "stash":
        return first not in ("list", "show")
    return True


def _operands(args: list[str]) -> list[str]:
    if "--" in args:
        cut = args.index("--")
        return _operands(args[:cut]) + args[cut + 1:]
    return [a for a in args if not a.startswith("-")]


def _written_by(name: str, args: list[str]) -> list[str]:
    """The arguments of one command that it writes to or removes."""
    if name in _WRITES_ALL:
        return _operands(args)
    if name in _WRITES_LAST:
        for index, arg in enumerate(args):
            if arg in ("-t", "--target-directory"):
                return args[index + 1:index + 2]
            if arg.startswith("--target-directory="):
                return [arg.partition("=")[2]]
        operands = _operands(args)
        if name == "install" and "-d" in args:
            return operands
        return operands[-1:] if len(operands) > 1 else []
    if name == "sed" and any(a.startswith(("-i", "--in-place")) for a in args):
        operands = _operands(args)
        return operands if any(a in ("-e", "-f") for a in args) else operands[1:]
    if name == "dd":
        return [a[3:] for a in args if a.startswith("of=")]
    return []


class Effects:
    def __init__(self) -> None:
        self.git_state = False
        self.writes: list[str] = []          # paths, joined with the directory a preceding `cd` moved to
        self.mentioned: list[str] = []       # every word
        self.writes_stdin_paths = False      # `... | xargs rm`: the targets can be any of `mentioned`


def effects(cmd: str) -> Effects:
    found = Effects()
    _collect(cmd, "", found, 0)
    return found


def _collect(cmd: str, cwd: str, found: Effects, depth: int) -> None:
    if depth > _MAX_DEPTH:
        return
    try:
        segments = _scan(cmd)
    except ValueError:                       # unterminated quote: read it as if the quotes were not there
        segments = _scan(cmd.replace("'", " ").replace('"', " ").replace("\\", " "))
    for segment in segments:
        found.mentioned.extend(segment.words)
        found.writes.extend(_join(cwd, path) for path in segment.writes)
        for word in segment.words:           # substitutions inside quotes still run
            start = word.find("$(")
            if start >= 0:
                _collect(word[start + 2:].rstrip(")"), cwd, found, depth + 1)
        cwd = _command(segment.words, segment.heredocs, cwd, found, depth)


def _join(cwd: str, path: str) -> str:
    path = os.path.expanduser(path)
    return os.path.join(cwd, path) if cwd else path


def _command(words: list[str], heredocs: list[str], cwd: str, found: Effects, depth: int) -> str:
    """Record what one simple command does; returns the directory the next command runs in."""
    rest = list(words)
    via_xargs = False
    while rest:
        if rest[0] in _KEYWORDS or _ASSIGNMENT.match(rest[0]):
            rest.pop(0)
            continue
        wrapper = os.path.basename(rest[0])
        if wrapper not in _WRAPPERS:
            break
        via_xargs = via_xargs or wrapper == "xargs"
        rest.pop(0)
        while rest and (rest[0].startswith("-") or _ASSIGNMENT.match(rest[0]) or _NUMBER.fullmatch(rest[0])):
            if rest.pop(0) in _WRAPPER_OPTIONS_WITH_VALUE and rest:
                rest.pop(0)
    if not rest:
        return cwd
    name, args = os.path.basename(rest[0]), rest[1:]

    if name in _SHELLS:
        flag = next((i for i, a in enumerate(args) if re.fullmatch(r"-[a-z]*c[a-z]*", a)), None)
        scripts = _operands(args[flag + 1:])[:1] if flag is not None else heredocs
        for script in scripts:
            _collect(script, cwd, found, depth + 1)
    elif name == "eval":
        _collect(" ".join(args), cwd, found, depth + 1)
    elif name == "cd":
        target = _operands(args)
        return _join(cwd, target[0]) if target else cwd
    elif name == "git":
        index = 0
        while index < len(args) and args[index].startswith("-"):
            index += 2 if args[index] in _GIT_OPTIONS_WITH_VALUE else 1
        if index < len(args) and _git_changes(args[index], args[index + 1:]):
            found.git_state = True
    elif name == "find":
        roots: list[str] = []
        for arg in args:
            if arg.startswith(("-", "(", "!")):
                break
            roots.append(arg)
        if "-delete" in args:
            found.writes.extend(_join(cwd, r) for r in roots)
        for index, arg in enumerate(args):
            if arg in ("-exec", "-execdir"):
                inner = args[index + 1:]
                end = next((i for i, a in enumerate(inner) if a in (";", "+")), len(inner))
                inner = inner[:end]
                if inner and os.path.basename(inner[0]) in ("rm", "mv"):
                    found.writes.extend(_join(cwd, r) for r in roots)
                _command(inner, [], cwd, found, depth + 1)
    else:
        found.writes.extend(_join(cwd, path) for path in _written_by(name, args))
        if via_xargs and name in _WRITES_ALL + _WRITES_LAST:
            found.writes_stdin_paths = True
    return cwd
