"""Read command positions, wrappers and nested shells from hook input."""

import io
import os
import re
import shlex
from bisect import bisect_left, bisect_right
from collections import deque, namedtuple
from itertools import accumulate, count


NESTED = {"ssh", "bash", "sh", "zsh", "powershell", "pwsh", "cmd", "wsl"}
REMOTE_OPTIONS = {
    "ssh": {"-p", "-i", "-l", "-o", "-F", "-J", "-S", "-L", "-R"},
    "wsl": {"-d", "--distribution", "-u", "--user", "--cd"},
}
WSL_EXEC_OPTIONS = {"-e", "--exec", "--"}
BASH_SHELLS = {"bash", "sh", "zsh"}
SHELL_COMMAND_OPTIONS = {"cmd": {"/c"}, "PowerShell": {"-command", "-c"}}
WRAPPERS = {"sudo", "time", "env", "command", "nohup", "exec"}
SUDO_OPTIONS = {"-u", "-g", "-h", "-p", "-C", "--user", "--group"}
WRAPPER_OPTIONS = {"-u", "--unset", "-C", "--chdir", "-a", "-f", "-o"}
TIMEOUT_OPTIONS = {"-k", "-s", "--kill-after", "--signal"}
XARGS_OPTIONS = {
    "-a", "-d", "-E", "-I", "-L", "-n", "-P", "-s", "--arg-file", "--delimiter",
    "--eof", "--replace", "--max-lines", "--max-args", "--max-procs", "--max-chars",
}
FIND_COMMAND_OPTIONS = {"-exec", "-execdir", "-ok", "-okdir"}
ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=")
POWERSHELL_ASSIGNMENT = re.compile(r"^\$\w+(?::\w+)?\s*=\s*")
CONTROL_WORDS = {"if", "while", "until"}
LEADING_KEYWORDS = {"then", "do", "else", "elif", "{", "(", "!"}
POWERSHELL_CONDITIONS = {"if", "elseif", "while", "until", "foreach", "for", "switch"}
POWERSHELL_BLOCKS = {"else", "do", "try", "catch", "finally"}
BASH_STRUCTURE = {"for", "fi", "done"}
CLOSING_WORDS = {")", "}"}
MENTION_COMMANDS = {
    "echo", "printf", "grep", "rg", "which", "type", "man",
    "select-string", "write-output", "write-host", "get-command",
}
BASH_ARM = re.compile(r"(?:case\s+.+?\s+in\s+)?\(?[^\s()]+")
BASH_FUNCTION = re.compile(r"[A-Za-z_][\w-]*\(\)")
BASH_GROUP = re.compile(r"(?:time(?:[ \t]+-p)?[ \t]+)?(?:\(\s*)+")
HEREDOC = re.compile(
    r"""\\[\s\S]|'[^']*'|"(?:\\.|[^"\\])*"|(?:^|(?<=\s))#[^\n]*|\n|\$\(\(|\(\(|[()]|"""
    r"""(?<!<)<<(?P<tabs>-?)(?!<)[ \t]*"""
    r"""(?:"(?P<double>[^"\n]*)"|'(?P<single>[^'\n]*)'|(?P<bare>[^\s'";&|()<>\\]+))"""
)
SHELL_MARK = re.compile(r"""\$\(|['"`()#\\]""")
SUBSTITUTION_MARKER = re.compile(r"\x00[0-9]+\x00")
REDIRECTION = re.compile(r"<<<|<<-?|>>|<>|[<>][&|]?")
HERE_OPENER = re.compile(r"""(?<![^\s(])@(['"])[ \t]*\r?\n""")


def here_string_close(command, index, tool_name):
    if tool_name != "PowerShell" or not (opener := HERE_OPENER.match(command, index)):
        return None
    closing = command.find("\n" + opener[1] + "@", opener.end() - 1)
    # A substitution can contain a line that looks like a closer.
    if closing < 0 or (opener[1] == '"' and command.find("$(", opener.end(), closing) >= 0):
        return None
    return closing + 1


def block_comment_end(command, index, tool_name):
    if command[index:index + 2] != "<#" or tool_name != "PowerShell":
        return None
    if index and not (command[index - 1].isspace() or command[index - 1] in ";|({,"):
        return None
    if index >= 2 and command[index - 2] == "`":
        return None
    closing = command.find("#>", index + 2)
    return closing + 2 if closing >= 0 else None


def shell_characters(command, tool_name, *, start=0, comments=True):
    escape = "\\" if tool_name == "Bash" else "`"
    quote = None
    index = start
    while index < len(command):
        char = command[index]
        if char == escape and quote != "'":
            index += 2
            continue
        if quote:
            if char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char == "@" and (closing := here_string_close(command, index, tool_name)) is not None:
            yield index, char, None
            index = closing + 1
            continue
        elif char == "<" and (end := block_comment_end(command, index, tool_name)) is not None:
            for position in range(index, end):
                yield position, " ", None
            index = end
            continue
        elif comments and char == "#" and (index == 0 or command[index - 1].isspace()):
            newline = command.find("\n", index)
            end = newline if newline >= 0 else len(command)
            yield index, char, end
            index = end
            continue
        else:
            yield index, char, None
        index += 1


def segments(command, tool_name="Bash", comments=None, *, with_offsets=False):
    def part(start, end):
        text = command[start:end]
        if with_offsets:
            return start + len(text) - len(text.lstrip()), text.strip()
        return text.strip()

    start = 0
    condition_depth = 0
    powershell = tool_name == "PowerShell"
    variable = False
    characters = shell_characters(command, tool_name)
    if powershell and "<#" in command:
        characters = list(characters)
        masked = list(command)
        for index, char, _ in characters:
            if char == " ":
                masked[index] = char
        command = "".join(masked)
    for index, char, comment_end in characters:
        if index < start:
            continue
        if comment_end is not None:
            yield part(start, index)
            if comments is not None:
                comments.append(command[index + 1:comment_end])
            if comment_end == len(command):
                return
            start = comment_end + 1
            condition_depth = 0
        elif char == "(" and powershell and (
            condition_depth or command[start:index].strip().lower() in POWERSHELL_CONDITIONS
        ):
            condition_depth += 1
        elif char == ")" and condition_depth:
            condition_depth -= 1
        elif powershell and char == "{" and command[index - 1:index] == "$":
            variable = True
        elif variable and char == "}":
            variable = False
        elif powershell and char in "{}" and not condition_depth and not variable:
            yield part(start, index)
            start = index + 1
        elif char in ";&|\n" and not condition_depth:
            background = (
                char == "&" and tool_name == "Bash"
                and (index == 0 or command[index - 1] not in "><")
                and command[index + 1:index + 2] != ">"
            )
            if char != "&" or command[index:index + 2] == "&&" or background:
                yield part(start, index)
                if command[index:index + 2] in {"&&", "||"}:
                    index += 1
                start = index + 1
    yield part(start, len(command))


def syntax_segment(segment, tool_name):
    if not any(char in segment for char in "()"):
        return segment, []
    parts = []
    inserted = []
    cursor = 0
    group = BASH_GROUP.match(segment) if tool_name == "Bash" else None
    for index, char, comment_end in shell_characters(segment, tool_name):
        if tool_name == "PowerShell":
            separate = char in "()"
        elif tool_name == "Bash" and char == ")":
            prefix = segment[:index]
            head = prefix.rsplit(None, 1)
            separate = BASH_ARM.fullmatch(prefix) or (
                not segment[index + 1:].strip(" \t)}") and (not head or "(" not in head[-1])
            )
        else:
            separate = group and char == "(" and index < group.end()
        if separate:
            inserted.append(index + len(inserted))
            inserted.append(index + 1 + len(inserted))
            parts.extend((segment[cursor:index], " ", char, " "))
            cursor = index + 1
    return "".join(parts) + segment[cursor:], inserted


def source_position(position, inserted):
    return position - bisect_left(inserted, position) if position is not None else None


Occurrence = namedtuple("Occurrence", "name word start end previous arguments line prefix")


def unquoted_word(word, tool_name):
    escape = "\\" if tool_name == "Bash" else "`"
    result = []
    chars = iter(word)
    for char in chars:
        if char == escape:
            char = next(chars, "")
            if char == "\n":
                continue
        elif char in "\"'":
            return None
        result.append(char)
    return "".join(result)


def word_spans(text, tool_name, *, grouping=True):
    start = visible = 0
    previous = None
    separators = ";&|(){}" if grouping else ";&|"
    for index, char, comment_end in shell_characters(text, tool_name):
        if not (char.isspace() or char in separators or comment_end is not None):
            visible += 1
            continue
        if start < index:
            raw = text[start:index]
            word = raw if visible == len(raw) else unquoted_word(raw, tool_name)
            yield start, index, word, previous
            previous = raw if word is None else word
        if not char.isspace() or char == "\n":
            previous = None
        start = comment_end if comment_end is not None else index + 1
        visible = 0
    if start < len(text):
        raw = text[start:]
        word = raw if visible == len(raw) else unquoted_word(raw, tool_name)
        yield start, len(text), word, previous


def command_occurrences(text, tool_name, names):
    for start, end, word, previous in word_spans(text, tool_name):
        if not word:
            continue
        name = command_name(strip_grouping(word))
        if name in names:
            left = text.rfind("\n", 0, start) + 1
            right = text.find("\n", end)
            if right == -1:
                right = len(text)
            yield Occurrence(name, word, start, end, previous, text[end:right].strip(),
                             text[left:right].strip(), text[left:start])


def unquote(word):
    return word[1:-1] if len(word) >= 2 and word[0] in "\"'" and word[-1] == word[0] else word


def strip_grouping(word):
    return word.lstrip("({").rstrip(")};")


def executable_spelling(word):
    return strip_grouping(word).replace("\\", "/").rsplit("/", 1)[-1].lower()


def split_commas(segment):
    result = list(segment)
    for index, char, _ in shell_characters(segment, "PowerShell", comments=False):
        if char == ",":
            result[index] = " "
    return "".join(result)


def without_here_string_quotes(segment):
    result = None
    for index, char in enumerate(segment):
        if char == "@" and (closing := here_string_close(segment, index, "PowerShell")) is not None:
            if result is None:
                result = list(segment)
            start = index + 1
            end = closing + 1
            result[start:end] = segment[start:end].replace("'", " ").replace('"', " ")
    return "".join(result) if result is not None else segment


def command_words(segment, posix=True, split_lists=False, *, keep_quotes=False):
    if split_lists:
        segment = split_commas(segment)
    text = without_here_string_quotes(segment) if not posix and "@" in segment else segment
    try:
        words = shlex.split(text, posix=posix)
    except ValueError:
        words = segment.split()
    if not posix and not keep_quotes:
        words = [unquote(word) for word in words]
    return words


def command_name(word):
    return os.path.splitext(word.replace("\\", "/").rsplit("/", 1)[-1])[0].lower()


def redirection_start(text, operator, tool_name):
    start = operator
    while start and text[start - 1].isdigit():
        start -= 1
    prefix = "&*" if tool_name == "PowerShell" else "&"
    if start == operator and start and text[start - 1] in prefix:
        start -= 1
    if start and not text[start - 1].isspace() and text[start - 1] not in ";&|({":
        return operator
    return start


def redirections(text, tool_name):
    if "<" not in text and ">" not in text:
        return
    cursor = 0
    for index, char, _ in shell_characters(text, tool_name):
        if index < cursor or char not in "<>":
            continue
        start = max(cursor, redirection_start(text, index, tool_name))
        operator = REDIRECTION.match(text, index)
        target = operator.end()
        while target < len(text) and text[target].isspace():
            target += 1
        end = next((
            position for position, char, comment in shell_characters(text, tool_name, start=target)
            if comment is not None or char.isspace() or char in ";&|<>"
        ), len(text))
        cursor = end
        yield start, end, operator


def without_redirections(text, tool_name):
    parts = []
    cursor = 0
    for start, end, _ in redirections(text, tool_name):
        parts.extend((text[cursor:start], " " * (end - start)))
        cursor = end
    return "".join(parts) + text[cursor:] if parts else text


def powershell_condition_end(words, start):
    if start >= len(words) or not words[start].startswith("("):
        return None
    condition = words[start:]
    ends = list(accumulate(map(len, condition)))
    depth = 0
    for index, char, _ in shell_characters("".join(condition), "PowerShell", comments=False):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return start + bisect_right(ends, index) + 1
    return None


def skip_options(words, value_options, *, stop_at_separator=False):
    while words and words[0].startswith("-"):
        option = words.pop(0)
        if stop_at_separator and option == "--":
            break
        if option in value_options and words:
            words.pop(0)


def xargs_arguments(words):
    args = words[1:]
    skip_options(args, XARGS_OPTIONS, stop_at_separator=True)
    return args


def mention_command(segment, words, tool_name):
    if not words:
        return False
    if words[0] in MENTION_COMMANDS:
        return True
    if "command" in segment:
        raw = command_words(segment, posix=tool_name == "Bash")
        return raw[:2] == ["command", "-v"]
    return False


def unread_occurrences(segment, tool_name, names, words, command_end):
    if mention_command(segment, words, tool_name):
        return
    for occurrence in command_occurrences(segment, tool_name, names):
        if occurrence.end != command_end:
            yield occurrence


def after_find_exec(record):
    return record.call.head == "find" and record.previous in FIND_COMMAND_OPTIONS


def unread_option_value(record):
    previous = record.previous
    return bool(
        previous and previous.startswith("-") and previous != "--"
        and not after_find_exec(record)
    )


CommandParts = namedtuple("CommandParts", "words index end block")


def leading_words(words, tool_name="Bash"):
    return command_parts(words, tool_name).words


def command_parts(raw_words, tool_name, prefix_assignments=None):
    powershell = tool_name == "PowerShell"
    words = [unquote(word) for word in raw_words] if powershell else list(raw_words)
    while words and words[-1] in CLOSING_WORDS:
        words.pop()
    end = len(words)
    # Assignments passed to a wrapper are separate from a command's prefix.
    in_prefix = True
    block = False
    while words:
        word = words[0]
        name = command_name(word)
        index = end - len(words)
        if powershell and word.lower() in POWERSHELL_CONDITIONS and (
            condition_end := powershell_condition_end(raw_words, index + 1)
        ):
            del words[:condition_end - index]
            in_prefix = True
            block = True
        elif powershell and word.lower() in POWERSHELL_BLOCKS and words[1:2] == ["{"]:
            del words[:2]
            block = True
        elif powershell and word == "}" and len(words) > 1 and (
            words[1].lower() in POWERSHELL_CONDITIONS or words[1].lower() in POWERSHELL_BLOCKS
        ):
            words.pop(0)
        elif tool_name == "Bash" and word == "case" and words[2:3] == ["in"]:
            del words[:3]
        elif tool_name == "Bash" and words[1:2] == ["{"] and BASH_FUNCTION.fullmatch(word):
            words.pop(0)
        elif tool_name == "Bash" and word == "function" and words[2:3] == ["{"]:
            del words[:2]
        elif tool_name == "Bash" and word == "function" and words[2:4] == ["()", "{"]:
            del words[:3]
        elif tool_name == "Bash" and "(" not in word and word.endswith(")"):
            words.pop(0)
        elif tool_name == "Bash" and "(" not in word.removeprefix("(") and words[1:2] == [")"]:
            del words[:2]
        elif tool_name == "Bash" and words == ["esac"]:
            words.pop(0)
        elif word in CONTROL_WORDS:
            in_prefix = True
            words.pop(0)
        elif word in LEADING_KEYWORDS:
            words.pop(0)
        elif word == "&" and tool_name != "Bash":
            in_prefix = False
            words.pop(0)
        elif ASSIGNMENT.match(word):
            if in_prefix and prefix_assignments is not None:
                prefix_assignments.append(word)
            words.pop(0)
        elif powershell and (assignment := POWERSHELL_ASSIGNMENT.match(" ".join(words[:2]))):
            if assignment.end() < len(word):
                words[0] = unquote(word[assignment.end():])
            else:
                words.pop(0)
                remainder = assignment.end() - len(word) - 1
                if remainder > 0:
                    words[0] = unquote(words[0][remainder:])
                    if not words[0]:
                        words.pop(0)
        elif name == "timeout":
            words = words[timeout_command_start(words):]
            in_prefix = True
        elif name in WRAPPERS:
            in_prefix = False
            words.pop(0)
            skip_options(words, SUDO_OPTIONS if name == "sudo" else WRAPPER_OPTIONS)
        else:
            words[0] = name
            break
    return CommandParts(words, end - len(words), end, block)


def joined_command(words):
    return words[0] if len(words) == 1 else shlex.join(words)


def nested_command(words):
    name = words[0]
    if name in REMOTE_OPTIONS:
        args = words[1:]
        if name == "wsl":
            for index, word in enumerate(args):
                if word in WSL_EXEC_OPTIONS:
                    return joined_command(args[index + 1:]), "Bash", True
        skip_options(args, REMOTE_OPTIONS[name])
        if name == "ssh" and args:
            args.pop(0)
        return joined_command(args), "Bash", True
    for index, word in enumerate(words[1:], 1):
        if name in BASH_SHELLS:
            matches = short_flag(word, "c")
            inner_tool = "Bash"
        else:
            inner_tool = "cmd" if name == "cmd" else "PowerShell"
            matches = word.lower() in SHELL_COMMAND_OPTIONS[inner_tool]
        if matches and index + 1 < len(words):
            inner = words[index + 1] if inner_tool == "Bash" else joined_command(words[index + 1:])
            return inner, inner_tool, False
    return "", "Bash", False


def short_flag(word, flag):
    return word.startswith("-") and not word.startswith("--") and flag in word[1:]


Heredoc = namedtuple("Heredoc", "start body_end end opener quoted")


def heredoc_bodies(command):
    if "<<" not in command:
        return
    pending = []
    cursor = 0
    arithmetic_depth = 0
    while match := HEREDOC.search(command, cursor):
        cursor = match.end()
        token = match[0]
        if token in {"$((", "(("}:
            arithmetic_depth += 2
        elif arithmetic_depth:
            if token == "(":
                arithmetic_depth += 1
            elif token == ")":
                arithmetic_depth -= 1
        elif match["tabs"] is not None:
            form = next(key for key in ("double", "single", "bare") if match[key] is not None)
            pending.append((match[form], match["tabs"], match.start(), form != "bare"))
        elif token == "\n" and pending:
            for delimiter, tabs, opener, quoted in pending:
                start = cursor
                indent = r"\t*" if tabs else ""
                closing = re.compile(r"^" + indent + re.escape(delimiter) + r"(?:\r?\n|$)", re.M)
                end = closing.search(command, cursor)
                cursor = end.end() if end else len(command)
                yield Heredoc(start, end.start() if end else cursor, cursor, opener, quoted)
            pending.clear()


def without_heredocs(command):
    parts = []
    start = 0
    for body in heredoc_bodies(command):
        if body.body_end == body.end:
            break
        parts.append(command[start:body.start])
        start = body.end
    parts.append(command[start:])
    return "".join(parts)


def substitutions(command, tool_name, *, heredoc=False):
    bash = tool_name == "Bash"
    escape = "\\" if bash else "`"
    quote = None
    stack = []
    cursor = 0
    here_close = -1
    for match in SHELL_MARK.finditer(command):
        start = match.start()
        if start < cursor:
            continue
        mark = match[0]
        if (
            mark == "#" and quote is None and start >= here_close and start and command[start - 1] == "<"
            and (end := block_comment_end(command, start - 1, tool_name)) is not None
        ):
            cursor = end
            continue
        if start < here_close and not stack and mark in {"'", '"'}:
            continue
        if quote is None and not stack and mark in {"'", '"'} and start and command[start - 1] == "@":
            closing = here_string_close(command, start - 1, tool_name)
            if closing is not None:
                here_close = closing
        if mark == escape and quote != "'":
            cursor = start + 2
        elif quote == "'":
            if mark == quote:
                quote = None
        elif stack and mark == stack[-1][0] and (quote is None or mark == "`"):
            _, begin, inner_start, quote = stack.pop()
            if not stack:
                yield begin, match.end(), command[inner_start:start]
        elif mark == "$(" or (bash and mark == "`") or (mark == "(" and stack and quote is None):
            stack.append(("`" if mark == "`" else ")", start, match.end(), quote))
            quote = None
        elif mark == quote:
            quote = None
        elif quote is None and (not heredoc or stack):
            if mark in {"'", '"'}:
                quote = mark
            elif mark == "#" and (
                start == 0 or command[start - 1].isspace() or (stack and start == stack[-1][2])
            ):
                newline = command.find("\n", start)
                cursor = newline if newline >= 0 else len(command)


def mask_substitutions(command, tool_name, markers, marker_indexes):
    # Shield separators and quotes until each substitution is parsed on its own.
    parts = []
    cursor = 0
    for start, end, inner in substitutions(command, tool_name):
        while (marker := f"\0{next(marker_indexes)}\0") in markers:
            pass
        markers[marker] = command[start:end], inner, tool_name
        parts.extend((command[cursor:start], marker))
        cursor = end
    return "".join(parts) + command[cursor:]


def argument_start(segment, index, tool_name):
    stream = io.StringIO(segment)
    lexer = shlex.shlex(stream, posix=tool_name == "Bash")
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        for _ in range(index + 1):
            lexer.get_token()
    except ValueError:
        return None
    return stream.tell()


def original_text(text, markers):
    def restore(match):
        marker = markers.get(match[0])
        return original_text(marker[0], markers) if marker else match[0]

    return SUBSTITUTION_MARKER.sub(restore, text)


def timeout_command_start(words):
    args = words[1:]
    skip_options(args, TIMEOUT_OPTIONS, stop_at_separator=True)
    return min(len(words) - len(args) + 1, len(words))


InvocationContext = namedtuple("InvocationContext", "scope offset segment arguments")
Invocation = namedtuple("Invocation", "words prefix_assignments arguments remote word segment tool_name head context")
UnreadInvocation = namedtuple("UnreadInvocation", "word call previous following")


class ShellRead(namedtuple("ShellRead", "records comments")):
    @property
    def calls(self):
        return [record for record in self.records if isinstance(record, Invocation)]

    @property
    def unread(self):
        return [record for record in self.records if isinstance(record, UnreadInvocation)]


def local_invocations(shell, *, include_unread=True):
    for record in shell.records:
        if isinstance(record, UnreadInvocation):
            if not include_unread:
                continue
            call = record.call
        else:
            call = record
        if not call.remote:
            yield call


def invocations(command, tool_name, *, names=None, candidate=None, prune_unmatched=False, skip_nested=None):
    """Read calls and comments. Prune unmatched text using a candidate pattern or the selected names. The skip_nested predicate receives prefix assignment words and returns true to skip the nested shell."""
    if prune_unmatched and candidate is None and names:
        candidate = re.compile(r"\b(?:" + "|".join(map(re.escape, sorted(names))) + r")\b", re.I)
    markers = dict.fromkeys(SUBSTITUTION_MARKER.findall(command))
    marker_indexes = count()
    comments = []

    def walk_substitutions(children, comments, remote, depth):
        for child in children:
            marker = markers.get(child[0])
            if marker is None:
                continue
            _, inner, tool_name = marker
            yield from walk(inner, tool_name, comments, remote, depth + 1)

    def invocation(words, prefixes, arguments, remote, word, source, tool_name, head, context):
        return Invocation(
            [original_text(word, markers) for word in words],
            [original_text(word, markers) for word in prefixes],
            original_text(arguments, markers),
            remote,
            original_text(word, markers),
            original_text(source, markers),
            tool_name,
            head,
            InvocationContext(*context, source, arguments),
        )

    def unread_records(part, tool_name, words, start, prefixes, source, context):
        command_end = len(part[:start].rstrip()) if start is not None else None
        for occurrence in unread_occurrences(part, tool_name, names, words, command_end):
            before = command_words(occurrence.prefix, posix=tool_name == "Bash")
            assignments = list(prefixes)
            for word in reversed(before):
                if not ASSIGNMENT.match(word):
                    break
                assignments.append(word)
            operands = without_redirections(occurrence.arguments, tool_name)
            arguments = command_words(operands, posix=tool_name == "Bash")
            call = invocation(
                [occurrence.name, *arguments], assignments, occurrence.arguments, False,
                occurrence.word, source, tool_name, words[0] if words else None, context,
            )
            following = part[occurrence.end:].lstrip()
            yield occurrence.end, UnreadInvocation(occurrence.word, call, occurrence.previous, following)

    def walk_in_order(records, children, comments, remote, depth):
        children = deque(children)
        for end, record in sorted(records, key=lambda event: event[0]):
            while children and children[0].end() <= end:
                yield from walk_substitutions((children.popleft(),), comments, remote, depth)
            yield record
        yield from walk_substitutions(children, comments, remote, depth)

    def walk(command, tool_name, comments, remote, depth):
        if depth > 20 or (candidate and not (candidate.search(command) or SUBSTITUTION_MARKER.search(command))):
            return
        if tool_name == "Bash":
            command = without_heredocs(command)
        masked = mask_substitutions(command, tool_name, markers, marker_indexes)
        for offset, part in segments(masked, tool_name, comments, with_offsets=True):
            source = part
            context = masked, offset
            if tool_name == "PowerShell" and (assignment := POWERSHELL_ASSIGNMENT.match(part)):
                # Give shlex a word boundary when the assignment touches its value.
                part = part[:assignment.end()].rstrip() + " " + part[assignment.end():]
            syntax, inserted = syntax_segment(part, tool_name)
            operands = without_redirections(syntax, tool_name)
            raw_words = command_words(operands, posix=tool_name == "Bash", keep_quotes=tool_name == "PowerShell")
            prefix_assignments = []
            parsed = command_parts(raw_words, tool_name, prefix_assignments)
            words, index = parsed.words, parsed.index
            children = list(SUBSTITUTION_MARKER.finditer(part))
            if not words or (tool_name == "Bash" and raw_words[index] in BASH_STRUCTURE):
                missed = unread_records(part, tool_name, words, None, prefix_assignments, source, context) if names and not remote else ()
                yield from walk_in_order(missed, children, comments, remote, depth)
                continue
            nested = words[0] in NESTED and not (skip_nested and skip_nested(prefix_assignments))
            if names is not None and words[0] == "xargs" and (args := xargs_arguments(words)):
                index += len(words) - len(args)
                words = [command_name(args[0]), *args[1:]]
            start = argument_start(operands, index, tool_name)
            if start is not None and operands != syntax:
                start = len(operands[:start].rstrip())
            start = source_position(start, inserted)
            arguments = part[start:].lstrip() if start is not None else " ".join(words[1:])
            if start is not None and parsed.end < len(raw_words) and (parsed.block or inserted):
                tail = argument_start(operands, parsed.end - 1, tool_name)
                if tail is not None and operands != syntax:
                    tail = len(operands) - len(operands[tail:].lstrip())
                tail = source_position(tail, inserted)
                arguments = part[start:tail].strip()
            keep = names is None or words[0] in names
            word = unquote(raw_words[index])
            if nested:
                inner, inner_tool, inner_remote = nested_command(words)
                if keep:
                    yield invocation(words, prefix_assignments, arguments, remote, word, source, tool_name, words[0], context)
                # Remote comments cannot affect local invocations.
                inner_comments = [] if inner_remote else comments
                external = (child for child in children if child[0] not in inner)
                yield from walk_substitutions(external, inner_comments, remote or inner_remote, depth)
                yield from walk(inner, inner_tool, inner_comments, remote or inner_remote, depth + 1)
                continue
            records = []
            if keep:
                call = invocation(words, prefix_assignments, arguments, remote, word, source, tool_name, words[0], context)
                records.append((start if start is not None else -1, call))
            if names and not remote and words[0] not in NESTED:
                records.extend(unread_records(part, tool_name, parsed.words, start, prefix_assignments, source, context))
            yield from walk_in_order(records, children, comments, remote, depth)

    records = list(walk(command, tool_name, comments, False, 0))
    return ShellRead(records, [original_text(comment, markers) for comment in comments])
