"""Require the safe browser launcher or an isolated headless profile."""

import re

from _common import command_calls_allowed, command_override_note, installed_tool
from shell_read import (
    command_words, executable_spelling, invocations, leading_words, local_invocations, segments,
    shell_characters, split_commas, syntax_segment, unquote, unread_option_value, without_heredocs,
    without_redirections, word_spans,
)


BROWSERS = {
    "chrome", "msedge", "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
    "microsoft-edge", "microsoft-edge-stable", "google chrome", "microsoft edge",
}
OVERRIDE = "raw-browser-ok"
VARIABLE = re.compile(r"\$(?:\{[A-Za-z_][\w:]*\}|[A-Za-z_][\w:]*)")
BASH_ARRAY_REFERENCE = re.compile(r"\$\{([A-Za-z_]\w*)\[@\]\}")
ASSIGNMENT = re.compile(r"^\$?[A-Za-z_][\w:]*$")
BASH_ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)=(.*)", re.S)
POWERSHELL_ASSIGNMENT = re.compile(r"\$([A-Za-z_][\w:]*)\s*=\s*(.*)", re.S)
BASH_WRITE = re.compile(r"([A-Za-z_]\w*)(?:\[[^\]]+\])?\+?=")
POWERSHELL_WRITE = re.compile(r"\$(?:\{([\w:]+)\}|([\w:]+))(?:\s*\[[^\]]+\])?\s*(?:[+\-*/%]?=|\+\+|--)")
BASH_BLOCK_END = {"if": "fi", "for": "done", "while": "done", "until": "done", "select": "done", "case": "esac"}
BASH_PREFIX = re.compile(r"\A(?:[({!]\s*|(?:then|elif|else|do|time(?:[ \t]+-p)?)\s+)+")
BASH_FUNCTION_PREFIX = re.compile(
    r"(?:function\s+[A-Za-z_][\w-]*(?:[ \t]*\([ \t]*\))?|[A-Za-z_][\w-]*[ \t]*\([ \t]*\))"
    r"(?:\s+|(?=[({])|$)"
)
BASH_CONDITION = re.compile(r"\A(?:if|while|until)\s+")
BASH_LITERAL = re.compile(
    r"'[^'\x00]*'"
    r'|"(?:\\[^\n\x00]|[^"\\$\x60\x00])*"'
    r"""|(?:\\[^\n\x00]|[^\s'"\\$\x60\x00()<>&|;])+""",
)
POWERSHELL_STRING = r"'(?:''|[^'\x00])*'" r'|"(?:\x60[^\x00]|[^"$\x60\x00])*"'
POWERSHELL_ARRAY = re.compile(rf"(?:{POWERSHELL_STRING})(?:\s*,\s*(?:{POWERSHELL_STRING}))*")
SPLAT = re.compile(r"@([A-Za-z_][\w:]*)")
LAUNCHERS = {"start-process", "start", "open", "xdg-open", "nohup"}
START_COMMANDS = {"start-process", "start"}
START_VALUE_OPTIONS = {
    "-credential", "-workingdirectory", "-windowstyle", "-redirectstandarderror",
    "-redirectstandardinput", "-redirectstandardoutput", "-verb", "-argumentlist",
    "-filepath", "-environment", "-erroraction", "-warningaction", "-informationaction",
    "-progressaction", "-errorvariable", "-warningvariable", "-informationvariable",
    "-outvariable", "-outbuffer", "-pipelinevariable",
}
START_OPTIONS = START_VALUE_OPTIONS | {
    "-loaduserprofile", "-nonewwindow", "-passthru", "-wait", "-usenewenvironment", "-verbose", "-debug",
}
START_ARGUMENT_STRING = re.compile(r"""'(?:''|[^'])*'|""" r'"(?:\x60.|""|[^"\x60])*"', re.S)
MENTIONS = {"cat", "sed", "git"}
TRIGGERS = {
    "--headless", "--remote-debugging-port", "--remote-debugging-pipe", "--print-to-pdf",
    "--screenshot", "--dump-dom",
}
PROFILE = "--user-data-dir"
REQUIRED = (
    "--disable-extensions", "--disable-default-apps", "--disable-component-update",
    "--disable-component-extensions-with-background-pages", PROFILE,
)


def browser_word(word):
    if word.startswith("-"):
        return False
    name, equals, value = word.partition("=")
    if equals and ASSIGNMENT.fullmatch(name):
        word = unquote(value)
    if "://" in word:
        return False
    spelling = executable_spelling(word)
    stem, _, suffix = spelling.rpartition(".")
    return spelling in BROWSERS or (stem in BROWSERS and re.fullmatch(r"[\w-]+", suffix) is not None)


def options(words):
    for index, word in enumerate(words):
        if not word.startswith("--"):
            continue
        option, equals, value = word.partition("=")
        if option == PROFILE:
            if not equals:
                value = words[index + 1] if index + 1 < len(words) else ""
                if value.startswith("-"):
                    continue
            if not unquote(value):
                continue
        yield option


def shell_words(text, tool_name):
    syntax, _ = syntax_segment(text, tool_name)
    return command_words(
        without_redirections(syntax, tool_name), posix=tool_name == "Bash", split_lists=tool_name == "PowerShell",
    )


def segment_words(segment, tool_name):
    words = shell_words(segment, tool_name)
    return words, leading_words(words, tool_name)


def literal_value(text, tool_name):
    if tool_name == "Bash":
        if text.startswith("(") and text.endswith(")"):
            items = text[1:-1]
            elements = []
            previous = 0
            for start, end, _, _ in word_spans(items, tool_name, grouping=False):
                element = items[start:end]
                if items[previous:start].strip(" \t\n") or not BASH_LITERAL.fullmatch(element):
                    return None
                elements.append(command_words(element)[0])
                previous = end
            if items[previous:].strip(" \t\n"):
                return None
            return True, elements
        if not text or BASH_LITERAL.fullmatch(text):
            return False, re.findall(r"[^ \t\n]+", command_words(text)[0]) if text else []
        return None
    array = text.startswith("@(") and text.endswith(")")
    items = text[2:-1].strip() if array else text
    if array and not items:
        return True, []
    if POWERSHELL_ARRAY.fullmatch(items):
        elements = [unquote(match[0]) for match in re.finditer(POWERSHELL_STRING, items)]
        if array or len(elements) > 1:
            return True, elements
    return None


def variable_reference(word, tool_name):
    if tool_name == "Bash" and not word.startswith("'"):
        if match := BASH_ARRAY_REFERENCE.fullmatch(unquote(word)):
            return match[1], True
        if VARIABLE.fullmatch(word):
            return word[1:].strip("{}"), False
    if tool_name == "PowerShell":
        if match := SPLAT.fullmatch(word):
            return match[1].lower(), True
        if VARIABLE.fullmatch(word):
            return word[1:].strip("{}").lower(), True
    return None


def significant_characters(text, tool_name):
    return "".join(
        char for _, char, comment in shell_characters(text, tool_name)
        if comment is None and (char == "\n" or not char.isspace())
    )


def update_groups(groups, characters, floor=0):
    for char in characters:
        if char in "({":
            groups.append(")" if char == "(" else "}")
        elif len(groups) > floor and char == groups[-1]:
            groups.pop()


def bash_command(text):
    command = BASH_PREFIX.sub("", text, count=1)
    if match := BASH_FUNCTION_PREFIX.match(command):
        command = BASH_PREFIX.sub("", command[match.end():], count=1)
    return command


def assignment_segments(source, tool_name):
    parts = [(offset, text) for offset, text in segments(source, tool_name, with_offsets=True) if text]
    parts.append((len(source), ""))
    groups = []
    blocks = []
    before = significant_characters(source[:parts[0][0]], tool_name)
    for (offset, text), (next_offset, _) in zip(parts, parts[1:]):
        update_groups(groups, before, blocks[-1][1] if blocks else 0)
        standalone = not groups and not blocks and not any(char in before for char in "&|")
        command = text
        if tool_name == "Bash":
            command = bash_command(text)
            prefix = text[:len(text) - len(command)]
            update_groups(groups, significant_characters(prefix, tool_name), blocks[-1][1] if blocks else 0)
            match = re.match(r"[a-z]+(?=\s|[({)}]|$)", command)
            keyword = match[0] if match else None
            if keyword in BASH_BLOCK_END:
                blocks.append((BASH_BLOCK_END[keyword], len(groups)))
            elif blocks and blocks[-1][0] == keyword:
                blocks.pop()
        update_groups(groups, significant_characters(command, tool_name), blocks[-1][1] if blocks else 0)
        after = significant_characters(source[offset + len(text):next_offset], tool_name)
        yield text, standalone and not groups and not blocks and after[:1] in (";", "\n")
        before = after


def written_names(text, tool_name):
    if tool_name == "PowerShell":
        if match := POWERSHELL_WRITE.match(text):
            yield (match[1] or match[2]).lower()
        words = shell_words(text, tool_name)
        if words and words[0].lower() in {"remove-variable", "clear-variable", "set-variable", "rv", "clv", "sv"}:
            for word in words[1:]:
                if word.lower().startswith(("-name:", "-name=")):
                    word = unquote(word[6:])
                if not word.startswith("-"):
                    yield word.lower().lstrip("$")
        return
    command = BASH_CONDITION.sub("", bash_command(text), count=1)
    words = command_words(command)
    if not words:
        return
    if words[0] == "unset":
        yield from (word.split("[", 1)[0] for word in words[1:] if not word.startswith("-"))
    elif words[0] in {"for", "select"} and len(words) > 1:
        yield words[1]
    elif words[0] in {"export", "local", "declare", "readonly", "typeset", "let"}:
        for word in words[1:]:
            if match := BASH_WRITE.match(word):
                yield match[1]
    else:
        for word in words:
            match = BASH_WRITE.match(word)
            if not match:
                break
            yield match[1]


def preceding_values(call):
    tool_name = call.tool_name
    if tool_name not in {"Bash", "PowerShell"}:
        return {}
    source = call.context.scope[:call.context.offset]
    powershell = tool_name == "PowerShell"
    assignment = POWERSHELL_ASSIGNMENT if powershell else BASH_ASSIGNMENT
    values = {}
    for segment, standalone in assignment_segments(source, tool_name):
        for name in written_names(segment, tool_name):
            values.pop(name, None)
        if standalone and (match := assignment.fullmatch(segment)):
            name, text = match.groups()
            name = name.lower() if powershell else name
            value = literal_value(text, tool_name)
            if value is not None:
                values[name] = value
    return values


def values_for(text, call):
    return preceding_values(call) if "$" in text or "@" in text else {}


def expanded_words(text, tool_name, values):
    if not values:
        return shell_words(text, tool_name)
    syntax, _ = syntax_segment(text, tool_name)
    raw = without_redirections(syntax, tool_name)
    if tool_name == "PowerShell":
        raw = split_commas(raw)
    words = []
    for start, end, _, _ in word_spans(raw, tool_name, grouping=False):
        word = raw[start:end]
        reference = variable_reference(word, tool_name)
        value = values.get(reference[0]) if reference else None
        if value is not None and value[0] == reference[1]:
            words.extend(value[1])
        else:
            words.extend(command_words(word, posix=tool_name == "Bash"))
    return words


def runs_renderer(words):
    if not words or words[0] not in {"python", "python3", "pythonw", "pythonw3", "py"}:
        return False
    arguments = iter(words[1:])
    for word in arguments:
        if word == "-" or word.startswith(("-c", "-m")):
            return False
        if word == "--":
            word = next(arguments, "")
        elif word.startswith("-"):
            if word in {"-W", "-X", "--check-hash-based-pycs"}:
                next(arguments, None)
            continue
        return executable_spelling(word) == "render_design.py"
    return False


def has_browser_reference(command, tool_name):
    if tool_name == "Bash":
        command = without_heredocs(command)
    for segment in segments(command, tool_name):
        words, leading = segment_words(segment, tool_name)
        if leading and (leading[0] in {"ssh", "wsl"} or runs_renderer(leading)):
            continue
        for index, word in enumerate(words):
            if index:
                previous = words[index - 1]
                if previous.startswith("-") and previous != "--" and "=" not in previous:
                    continue
            if browser_word(word):
                return True
    return False


def parameter_spelling(word):
    return word.partition("=")[0].partition(":")[0]


def start_parameter(spelling):
    name = spelling.lower()
    if name == "-args":
        return "-argumentlist"
    if name in START_OPTIONS:
        return name
    matches = [option for option in START_OPTIONS if option.startswith(name)]
    return matches[0] if len(matches) == 1 else None


def option_value(words, option, normalize=str.lower):
    for index, word in enumerate(words):
        spelling = parameter_spelling(word)
        if normalize(spelling) != option:
            continue
        if len(spelling) < len(word):
            value = word[len(spelling) + 1:]
        else:
            value = words[index + 1] if index + 1 < len(words) else ""
        return unquote(value)
    return None


def launcher_target(name, words):
    if name == "open":
        target = option_value(words, "-a")
        if target is not None:
            return target
    if name in START_COMMANDS:
        target = option_value(words, "-filepath", normalize=start_parameter)
        if target is not None:
            return target
    arguments = iter(words)
    for word in arguments:
        if word == "--":
            return unquote(next(arguments, ""))
        if not word.startswith("-"):
            return unquote(word)
        if (
            name in START_COMMANDS and parameter_spelling(word) == word
            and start_parameter(word) in START_VALUE_OPTIONS
        ):
            next(arguments, None)
    return None


def powershell_space_words(text, *, grouping=False):
    start = depth = 0
    for index, char, _ in shell_characters(text, "PowerShell", comments=False):
        if grouping and char == "(":
            depth += 1
        elif grouping and char == ")" and depth:
            depth -= 1
        elif not depth and char.isspace():
            if start < index:
                yield text[start:index]
            start = index + 1
    if start < len(text):
        yield text[start:]


def start_parameters(text):
    raw = without_redirections(text, "PowerShell")
    words = []
    for word in powershell_space_words(raw, grouping=True):
        if words and (word.startswith(",") or words[-1].endswith(",")):
            words[-1] += word
        else:
            words.append(word)
    return words


def start_invocation(words):
    named = {}
    positional = []
    remaining = iter(words)
    for word in remaining:
        if word == "--":
            positional.extend(remaining)
            break
        if not word.startswith("-") or word.startswith("--") or word == "-":
            positional.append(word)
            continue
        spelling = parameter_spelling(word)
        parameter = start_parameter(spelling)
        if parameter in START_VALUE_OPTIONS:
            value = word[len(spelling) + 1:] if len(spelling) < len(word) else next(remaining, "")
            named.setdefault(parameter, value)
    positional = iter(positional)
    target = named.get("-filepath")
    if target is None:
        target = next(positional, "")
    arguments = named.get("-argumentlist")
    if arguments is None:
        arguments = next(positional, None)
    return unquote(target), arguments


def launch_invocation(call):
    name = call.words[0]
    if name not in LAUNCHERS:
        return call.word, None
    if name in START_COMMANDS and call.tool_name == "PowerShell":
        return start_invocation(start_parameters(call.context.arguments))
    if call.tool_name == "PowerShell":
        words = shell_words(call.context.arguments, call.tool_name)
    else:
        words = call.words[1:]
    return launcher_target(name, words), None


def launch_words(call, argument_list):
    if argument_list is None:
        text = call.context.arguments
    elif START_ARGUMENT_STRING.fullmatch(argument_list):
        quote = argument_list[0]
        text = unquote(argument_list).replace(quote * 2, quote)
        if quote == '"':
            text = re.sub(r"\x60([\"\x60])", r"\1", text)
        return [unquote(word) for word in powershell_space_words(text)]
    else:
        text = argument_list
    return expanded_words(text, call.tool_name, values_for(text, call))


def unread_browser(record):
    call = record.call
    if call.remote or not browser_word(record.word):
        return False
    if call.head in BROWSERS | LAUNCHERS | MENTIONS or (call.head and VARIABLE.fullmatch(call.head)):
        return False
    if unread_option_value(record):
        return False
    _, leading = segment_words(call.segment, call.tool_name)
    return not runs_renderer(leading)


def browser_launches(shell):
    for call in local_invocations(shell, include_unread=False):
        target, argument_list = launch_invocation(call)
        if target and (browser_word(target) or VARIABLE.fullmatch(target)):
            yield call.segment, target, launch_words(call, argument_list)
    for record in shell.unread:
        if not unread_browser(record):
            continue
        call = record.call
        text = call.context.segment
        values = values_for(text, call)
        following = expanded_words(record.following, call.tool_name, values)
        if not TRIGGERS.isdisjoint(options(following)):
            yield call.segment, call.word, expanded_words(text, call.tool_name, values)


def refusal(wrapper, missing):
    return (
        "browser-guard: blocked a hand-started headless browser. A headless Chrome or Edge on a fresh profile "
        "installs its default apps, and a killed run leaves them in the Temp folder.\n"
        "For a screenshot or a PDF run instead:\n"
        f'  python "{wrapper}" <file or URL> --out <folder>        '
        "(add --pdf for a PDF; --wait-for <selector> and --script <file> are available)\n"
        "For a browser that must stay alive, add the missing options and run it with TEMP, TMP and the profile "
        "inside one per run folder under the scratchpad, deleted afterwards.\n"
        f'Missing here: {" ".join(missing)}\n'
    ) + command_override_note("this launch", OVERRIDE, as_written=True)


def check(command, tool_name, payload, home):
    wrapper = installed_tool(home, "tools/render_design.py")
    if not wrapper:
        return None
    variables = {match[0].lower() for match in VARIABLE.finditer(command)}
    shell = invocations(command, tool_name, names=BROWSERS | LAUNCHERS | variables)
    launches = list(browser_launches(shell))
    named_browser = any(browser_word(target) for _, target, _ in launches)
    if not named_browser and launches:
        named_browser = has_browser_reference(command, tool_name)
    refused = {}
    missing = set()
    if named_browser:
        for segment, _, words in launches:
            present = set(options(words))
            absent = set(REQUIRED) - present
            if absent and not TRIGGERS.isdisjoint(present):
                refused[segment] = None
                missing.update(absent)
    if command_calls_allowed(home, payload, shell.comments, OVERRIDE, "raw-browser-log.jsonl", list(refused)):
        return None
    return refusal(wrapper, [option for option in REQUIRED if option in missing])
