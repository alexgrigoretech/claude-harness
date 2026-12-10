"""Refuse file writes made with multi-line shell arguments or input."""

import os
import re

from _common import append_jsonl, command_calls_allowed, command_override_note, utc_timestamp
from shell_read import (
    POWERSHELL_ASSIGNMENT, command_parts, command_words, executable_spelling, heredoc_bodies, invocations, leading_words,
    local_invocations, redirections, segments, shell_characters, skip_options,
    split_commas, substitutions, syntax_segment, unquote, without_redirections, word_spans,
)


OVERRIDE = "heredoc-write-ok"
LONG = "-" * 2
NON_FILE_TARGETS = {"/dev/null", "/dev/stdout", "/dev/stderr", "&1", "&2"}
BASH_GROUP_MARKER = re.compile(r"\((?!\()|\)|[{}](?=$|[\s<>&()])")
BASH_GROUP_CLOSERS = {"(": ")", "{": "}"}
PYTHON = re.compile(r"(?:python(?:3(?:\.\d+)?)?|py)(?:\.exe)?")
NODE = re.compile(r"node(?:\.exe)?")
INLINE_SCRIPT = re.compile(rf"\A(?:(?=.*-c).*?{PYTHON.pattern}|(?=.*-e).*?{NODE.pattern})", re.I | re.S)
INLINE_QUOTING = str.maketrans("", "", "'\"\\`")
PYTHON_WRITE = re.compile(
    r"\bopen\s*\(|\.\s*(?:write_text|write_bytes)\s*\(|"
    r"\b(?:os\s*\.\s*(?:replace|rename)|shutil\s*\.\s*(?:copy\w*|move))\s*\("
)
WRITE_ATTRIBUTES = {"write_text", "write_bytes"}
WRITE_CALLS = {("os", "replace"), ("os", "rename"), ("shutil", "move")}
OPEN_MODE = re.compile(r"[bt+]*[rwax][bt+]*")
NODE_WRITE = re.compile(
    r""""(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*'|`(?:\\[\s\S]|[^`\\])*`|"""
    r"""//[^\n]*|/\*[\s\S]*?\*/|(?P<write>\b(?:writeFile(?:Sync)?|appendFile(?:Sync)?)\s*\()"""
)
HERE_OPENER = re.compile(r"@(['\"])[ \t]*\r?\n")
HERE_MARKER = re.compile(r"\x00here\d+\x00")
FILE_METHOD = re.compile(r"\[(?:System\.)?IO\.File\]::(?:WriteAllText|WriteAllLines|AppendAllText)\s*\(", re.I)
CONTENT_COMMANDS = {"set-content", "add-content", "out-file", "sc", "ac"}
PATH_PARAMETERS = {"-path", "-literalpath", "-filepath", "-pspath", "-lp"}
CONTENT_PARAMETERS = {"-value", "-inputobject"}
CONTENT_VALUE_OPTIONS = PATH_PARAMETERS | CONTENT_PARAMETERS | {
    "-encoding", "-width", "-stream", "-filter", "-include", "-exclude", "-credential",
    "-erroraction", "-warningaction", "-informationaction", "-outvariable", "-outbuffer", "-pipelinevariable",
}
INTERPRETER_OPTIONS = {
    "python": {"-W", "-X", "-Q"},
    "node": {"-r", "-C", *(LONG + name for name in ("require", "import", "conditions", "loader", "experimental-loader"))},
}


def open_writes(call, module, ast):
    mode = next((keyword.value for keyword in call.keywords if keyword.arg == "mode"), None)
    args = [mode] if mode is not None else call.args[1:2]
    if mode is None and isinstance(call.func, ast.Attribute) and module not in {
            "io", "_io", "builtins", "codecs", "gzip", "bz2", "lzma", "os",
    }:
        args += call.args[:1]
    for arg in args:
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and OPEN_MODE.fullmatch(arg.value):
            return any(flag in arg.value for flag in "wax+")
    return False


def callee(call, ast):
    function = call.func
    if isinstance(function, ast.Attribute):
        owner = function.value
        return (owner.id if isinstance(owner, ast.Name) else None), function.attr
    return None, function.id if isinstance(function, ast.Name) else None


def python_writes(script):
    if not PYTHON_WRITE.search(script):
        return False
    import ast
    from textwrap import dedent

    try:
        tree = ast.parse(dedent(script))
    except (SyntaxError, ValueError, RecursionError):
        return False
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        module, name = callee(call, ast)
        if (
            (isinstance(call.func, ast.Attribute) and name in WRITE_ATTRIBUTES)
            or (module, name) in WRITE_CALLS
            or (module == "shutil" and name.startswith("copy"))
            or (name == "open" and open_writes(call, module, ast))
        ):
            return True
    return False


def interpreter(words):
    if not words:
        return None, []
    name = executable_spelling(words[0])
    if name in {"uv", "uv.exe"} and words[1:2] == ["run"]:
        words = words[2:]
        if not words:
            return None, []
        name = executable_spelling(words[0])
    if PYTHON.fullmatch(name):
        return "python", words[1:]
    if NODE.fullmatch(name):
        return "node", words[1:]
    return None, []


def interpreter_input(kind, args):
    rest = iter(args)
    for arg in rest:
        if arg == ("-c" if kind == "python" else "-e"):
            return "inline", next(rest, "")
        if arg == "-":
            return "stdin", ""
        if arg == LONG:
            return ("stdin" if next(rest, "-") == "-" else "other"), ""
        if arg in {"-m", "-h", "-V", LONG + "help", LONG + "version"} or not arg.startswith("-"):
            return "other", ""
        if arg in INTERPRETER_OPTIONS[kind]:
            next(rest, None)
    return "stdin", ""


def script_writes(kind, script):
    if kind == "python":
        return python_writes(script)
    return kind == "node" and any(match["write"] for match in NODE_WRITE.finditer(script))


def message_command(words):
    if not words:
        return False
    name, *args = words
    kind, operands = interpreter(words)
    if kind == "python" and operands and executable_spelling(operands[0]) == "ghx.py":
        name, args = "ghx", operands[1:]
    if name == "git":
        skip_options(args, {"-C", "-c", LONG + "git-dir", LONG + "work-tree", LONG + "namespace"})
        return bool(args and args[0] in {"commit", "tag"})
    if name not in {"gh", "ghx"} or len(args) < 3:
        return False
    subject, action, *options = args
    if subject not in {"pr", "issue", "release"} or (
        action not in {"create", "edit"} and (action != "comment" or subject == "release")
    ):
        return False
    return any(
        option.split("=", 1)[0] == LONG + "body" or option == LONG + "body-file=-"
        or (option in {LONG + "body-file", "-F"} and options[index + 1:index + 2] == ["-"])
        for index, option in enumerate(options)
    )


def words_of(part, tool_name):
    syntax, _ = syntax_segment(part, tool_name)
    return leading_words(command_words(without_redirections(syntax, tool_name), posix=tool_name == "Bash"), tool_name)


def stdout_redirects(part, tool_name, redirects):
    """Return whether output is diverted and the first file redirect, if any."""
    diverted = False
    for start, end, operator in redirects:
        spelling = operator[0]
        if tool_name == "Bash":
            if not spelling.startswith(">") or part[start:operator.start()] not in {"", "1", "&"}:
                continue
        elif spelling not in {">", ">>"}:
            continue
        diverted = True
        target = unquote(part[operator.end():end].strip())
        # A redirect can divert stdout without writing to a file.
        if not target or target in NON_FILE_TARGETS or (
            tool_name == "PowerShell" and target.lower() == "$null"
        ) or (
            spelling == ">&" and (target == "-" or (target.isascii() and target.isdigit()))
        ):
            continue
        return True, (spelling, target)
    return diverted, None


def powershell_file_redirect(part):
    return stdout_redirects(part, "PowerShell", redirections(part, "PowerShell"))[1]


def blank(text):
    return re.sub(r"[^\r\n]", " ", text)


def splice(text, spans):
    parts = []
    cursor = 0
    for start, end, replacement in spans:
        parts.extend((text[cursor:start], replacement))
        cursor = end
    return "".join(parts) + text[cursor:]


def single_pipe(separator, tool_name):
    visible = "".join(char for _, char, comment in shell_characters(separator, tool_name) if comment is None)
    return visible.strip() == "|"


def bash_heredoc_segments(outer):
    # Keep clobber redirects in the segment that owns them.
    masked = splice(outer, (
        (operator.end() - 1, operator.end(), " ")
        for _, _, operator in redirections(outer, "Bash") if operator[0] == ">|"
    ))
    for offset, part in segments(masked, "Bash", with_offsets=True):
        if part:
            yield offset, outer[offset:offset + len(part)]


def bash_group_output(part, groups):
    output = False
    depth = len(groups)
    while match := BASH_GROUP_MARKER.match(part):
        marker = match[0]
        if marker in BASH_GROUP_CLOSERS:
            groups.append([BASH_GROUP_CLOSERS[marker], False])
        elif groups and groups[-1][0] == marker:
            output |= groups.pop()[1]
        else:
            break
        part = part[match.end():].lstrip()
    if len(groups) > depth and ")" in part and "case" not in command_words(part):
        balance = sum((char == "(") - (char == ")") for _, char, _ in shell_characters(part, "Bash"))
        while balance < 0 and len(groups) > depth and groups[-1][0] == ")":
            groups.pop()
            balance += 1
    return part, output


def bash_heredoc_writes(command, outer, by_opener, writes):
    previous_end = 0
    previous_inputs = []
    previous_group = False
    group_output_pending = False
    groups = []
    for offset, part in bash_heredoc_segments(outer):
        redirects = list(redirections(part, "Bash"))
        inputs = [by_opener[offset + op.start()] for _, _, op in redirects if offset + op.start() in by_opener]
        connected = (previous_inputs or previous_group) and single_pipe(outer[previous_end:offset], "Bash")
        if groups and group_output_pending and not connected:
            groups[-1][1] = True
        from_pipe = connected and not any(
            op[0].startswith("<") and part[start:op.start()] in {"", "0"} for start, _, op in redirects
        )
        script_inputs = inputs or (previous_inputs if from_pipe else [])
        previous_end = offset + len(part)
        command_part, closed_group = bash_group_output(part, groups)
        group_output = closed_group or (previous_group and from_pipe)
        diverted, redirect = stdout_redirects(part, "Bash", redirects)
        previous_inputs, previous_group = ([], False) if diverted else (script_inputs, group_output)
        group_output_pending = False
        if not (script_inputs or group_output):
            continue
        words = words_of(command_part, "Bash")
        if message_command(words):
            continue
        group_output_pending = bool(previous_inputs or previous_group)
        name = "group" if closed_group else words[0] if words else "shell"
        if redirect:
            operator, target = redirect
            writes.append(("heredoc to a file", f"{name} {operator} {target} (heredoc)"))
        elif name == "tee":
            args = words[1:]
            positional = args.index(LONG) if LONG in args else len(args)
            files = [arg for index, arg in enumerate(args)
                     if (index > positional or arg == "-" or not arg.startswith("-")) and arg not in NON_FILE_TARGETS]
            if files:
                writes.append(("heredoc to a file", f"tee {files[0]} (heredoc)"))
        elif script_inputs:
            kind, args = interpreter(words)
            if kind and interpreter_input(kind, args)[0] == "stdin" and any(
                script_writes(kind, command[body.start:body.body_end]) for body in script_inputs
            ):
                writes.append(("interpreter heredoc that writes files", f"{kind} (heredoc)"))


def bash_heredocs(command, writes, depth=0):
    if "<<" not in command:
        return command
    bodies = list(heredoc_bodies(command if command.endswith("\n") else command + "\n"))
    shell = splice(command, (
        (body.start, body.end, blank(command[body.start:body.end])) for body in bodies
    ))
    spans = []
    for start, end, _ in substitutions(shell, "Bash"):
        inner = command[start + (2 if command.startswith("$(", start) else 1):end - 1]
        if depth < 20:
            bash_heredocs(inner, writes, depth + 1)
        spans.append((start, end, "_" * (end - start)))
    if bodies:
        outer = splice(shell, spans)
        bash_heredoc_writes(command, outer, {body.opener: body for body in bodies}, writes)
        # The bodies are masked, so the invocation reader must leave subsequent commands in place.
        shell = splice(shell, (
            (body.opener, body.opener + 3, " < ") if command.startswith("<<-", body.opener)
            else (body.opener, body.opener + 1, " ")
            for body in bodies
        ))
    return shell


def here_strings(command):
    spans = []
    bodies = {}
    cursor = 0
    while opener := next((
        match for index, char, _ in shell_characters(command, "PowerShell", start=cursor)
        if char == "@" and (match := HERE_OPENER.match(command, index))
    ), None):
        closing = re.compile(r"^" + opener[1] + "@", re.M).search(command, opener.end())
        marker = f"\0here{len(bodies)}\0"
        end = closing.start() if closing else len(command)
        bodies[marker] = command[opener.end():end]
        cursor = closing.end() if closing else len(command)
        spans.append((opener.start(), cursor, marker))
    return splice(command, spans), bodies


def powershell_variable(word):
    if word.startswith("'"):
        return ""
    word = unquote(word).lower()
    if word.startswith("${") and word.endswith("}"):
        return "$" + word[2:-1]
    return word


def content_variable(operands, variables):
    raw_words = command_words(operands, posix=False, keep_quotes=True)
    parsed = command_parts(raw_words, "PowerShell")
    args = iter(raw_words[parsed.index + 1:parsed.end])
    named_path = False
    positional = []
    for arg in args:
        if not arg.startswith("-"):
            positional.append(arg)
            continue
        option, colon, value = arg.partition(":")
        option = option.lower()
        if option in CONTENT_VALUE_OPTIONS:
            value = value if colon else next(args, "")
            if option in CONTENT_PARAMETERS and powershell_variable(value) in variables:
                return True
            named_path |= option in PATH_PARAMETERS
    return any(powershell_variable(arg) in variables for arg in positional[int(not named_path):])


def variable_file_method(part, variables):
    visible = {index for index, char, _ in shell_characters(part, "PowerShell") if char == "["}
    for method in FILE_METHOD.finditer(part):
        if method.start() not in visible:
            continue
        depth = 1
        for index, char, _ in shell_characters(part, "PowerShell", start=method.end()):
            depth += int(char == "(") - int(char == ")")
            if not depth:
                arguments = split_commas(part[method.end():index])
                if any(powershell_variable(arguments[start:end]) in variables
                       for start, end, _, _ in word_spans(arguments, "PowerShell")):
                    return method[0][:-1].rstrip()
                break
    return None


def powershell_variable_target(part, name, variables):
    syntax, _ = syntax_segment(part, "PowerShell")
    operands = without_redirections(syntax, "PowerShell")
    if name in CONTENT_COMMANDS:
        return name if content_variable(operands, variables) else None
    if powershell_variable(operands.strip("() \t")) in variables and (
        redirect := powershell_file_redirect(syntax)
    ):
        return " ".join(redirect)
    return variable_file_method(part, variables)


def powershell_writes(command, bodies, writes):
    piped = []
    piped_variable = False
    variables = set()
    assignment = None
    previous_end = 0
    for offset, part in segments(command, "PowerShell", with_offsets=True):
        if not part:
            continue
        if assignment:
            variable = assignment[0].partition("=")[0].strip().lower()
            if assignment.string[assignment.end():].strip("() \t") in bodies:
                variables.add(variable)
            else:
                variables.discard(variable)
        assignment = POWERSHELL_ASSIGNMENT.match(part)
        inputs = [marker for marker in HERE_MARKER.findall(part) if marker in bodies]
        connected = (piped or piped_variable) and single_pipe(command[previous_end:offset], "PowerShell")
        from_pipe = piped if connected else []
        from_variable_pipe = connected and piped_variable
        previous_end = offset + len(part)
        piped = []
        piped_variable = powershell_variable(part.strip("() \t")) in variables
        if not (inputs or from_pipe or from_variable_pipe or variables):
            continue
        words = words_of(part, "PowerShell")
        name = words[0] if words else "shell"
        if message_command(words):
            continue
        target = name if name in CONTENT_COMMANDS and (inputs or from_pipe or from_variable_pipe) else None
        if inputs and target is None:
            visible = "".join(char for _, char, _ in shell_characters(part, "PowerShell"))
            syntax, _ = syntax_segment(part, "PowerShell")
            if method := FILE_METHOD.search(visible):
                target = method[0][:-1].rstrip()
            elif redirect := powershell_file_redirect(syntax):
                target = " ".join(redirect)
        if target is None and variables:
            target = powershell_variable_target(part, name, variables)
        if target:
            writes.append(("here-string to a file", f"{target} (here-string)"))
        elif from_pipe:
            kind, args = interpreter(words)
            if kind == "python" and interpreter_input(kind, args)[0] == "stdin" and any(
                python_writes(bodies[marker]) for marker in from_pipe
            ):
                writes.append(("interpreter here-string that writes files", "python (here-string)"))
        if inputs and (part.strip("() \t") in inputs or name == "write-output"):
            piped = inputs


def powershell_argument(word):
    value = unquote(word)
    if value != word and word.startswith("'"):
        return value.replace("''", "'")
    if value != word and word.startswith('"'):
        return re.sub(r'`([`"$])|("\")', lambda match: match[1] or '"', value)
    return value


def inline_writes(shell, bodies, writes):
    for call in local_invocations(shell, include_unread=False):
        kind, args = interpreter([call.word, *call.words[1:]])
        if not kind:
            continue
        if call.tool_name == "PowerShell":
            text = without_redirections(call.arguments, call.tool_name)
            args = [powershell_argument(text[start:end]) for start, end, _, _ in word_spans(text, call.tool_name)]
            if executable_spelling(call.word) in {"uv", "uv.exe"}:
                args = args[2:]
        source, script = interpreter_input(kind, args)
        script = bodies.get(script, script)
        if source == "inline" and "\n" in script and script_writes(kind, script):
            option = "-c" if kind == "python" else "-e"
            writes.append((f"multi-line {kind} {option} that writes files", f"{kind} {option} (multi-line script)"))


def check(command, tool_name, payload, home):
    writes = []
    bodies = {}
    if tool_name == "Bash":
        command = bash_heredocs(command, writes)
    else:
        command, bodies = here_strings(command)
        if bodies:
            powershell_writes(command, bodies, writes)
    inline = INLINE_SCRIPT.match(command.translate(INLINE_QUOTING))
    if not (inline or writes):
        return None
    shell = invocations(command, tool_name)
    if inline:
        inline_writes(shell, bodies, writes)
    calls = [call for _, call in writes]
    if command_calls_allowed(home, payload, shell.comments, OVERRIDE, "heredoc-write-log.jsonl", calls):
        return None
    kinds = list(dict.fromkeys(kind for kind, _ in writes))
    session = payload.get("session_id")
    try:
        append_jsonl(home / ".claude" / "heredoc-write-refused.jsonl", {
            "timestamp": utc_timestamp(),
            "cwd": payload.get("cwd") or os.getcwd(),
            "session": session if isinstance(session, str) else None,
            "tool": tool_name,
            "kinds": kinds,
            "calls": calls,
        })
    except (OSError, ValueError):
        pass
    return (
        f"heredoc-write-guard: blocked a file write through the shell ({', '.join(kinds)}).\n"
        "Text sent through shell quoting can break on quotes, backticks or code fences, "
        "and the failure also skips whatever was chained after it.\n"
        "Use the Write tool to put the file or patch script in the project's .scratch/ folder "
        "or the session scratchpad, then run scripts by path (python <path>). "
        "Use the Edit tool for edits to an existing file.\n"
        + command_override_note("a shell file write", OVERRIDE)
    )
