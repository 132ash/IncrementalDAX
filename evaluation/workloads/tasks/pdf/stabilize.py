"""Reviewed edits to the verified SaM0K5uw trunk only.

Keep the installation, builds and independent verifier. Correct the font
comparison and its local regressions, including the negative-control run.
The caller pins the donor and records new exit codes and output.
"""

import re
import shlex


_PIPE = re.compile(r"\| head(?: -([1-9][0-9]*))?(?= && | \| sed -E |;|$)", re.M)
_NPM_LOG = (r"s@^(npm error A complete log of this run can be found in: .*/)"
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}_[0-9]{2}_[0-9]{2}_[0-9]{3}Z"
            r"(-debug-[0-9]+\.log)$@\1<time>\2@")
_NPM_TIME = r"s/^(added [0-9]+ packages in )[0-9]+(\.[0-9]+)?(ms|s|m)$/\1<duration>/"
_GULP = (r"s/^\[[0-9]{2}:[0-9]{2}:[0-9]{2}\] /[time] /; "
         r"s/^(\[time\] Finished '[^']+' after )[0-9]+(\.[0-9]+)? (ms|s|min)$/\1<duration>/")
_JASMINE = r"s/^Finished in [0-9]+(\.[0-9]+)? seconds?$/Finished in <duration>/"

# Standard Type 1 resources can have different loaded IDs even when they are
# identical references to a built-in font. Only the descriptor-free branch
# may provide this extra identity. Exclude all PDF overrides (e.g. Encoding,
# Widths and ToUnicode), font remapping and external CSS substitutions.
_RETURN = "return new Font(baseFontName, file, newProperties, this.options);"
_FACE = """const face = new Font(baseFontName, file, newProperties, this.options);
        if (
          type === "Type1" &&
          !cssFontInfo &&
          standardFontName === baseFontName &&
          [...dict.getKeys()].every(key => ["Type", "Subtype", "BaseFont"].includes(key))
        ) {
          face.textContentBaseFont = baseFontName;
        }
        return face;"""
_CHANGE = "currentTextState.loadedName !== textState.loadedName"
_DIFFERENT = f"""({_CHANGE} &&
            (!textState.font?.textContentBaseFont ||
              currentTextState.font?.textContentBaseFont !==
                textState.font.textContentBaseFont))"""

# Reuse the three original fragments and their coordinates. Adjacent boxes
# can overlap, so the expected width is the distance between outer edges.
_MERGED = """
      const first = fragments[0], last = fragments.at(-1);
      expect(items.length).toEqual(1);
      expect(items[0].str).toEqual(fragments.map(part => part.str).join(""));
      expect(items[0].transform).toEqual(first.transform);
      expect(items[0].height).toEqual(first.height);
      expect(items[0].dir).toEqual(first.dir);
      expect(items[0].hasEOL).toEqual(last.hasEOL);
      expect(items[0].width).toBeCloseTo(
        last.transform[4] + last.width - first.transform[4], 8
      );
      await loadingTask.destroy();"""

_CONFIG_TEST = """
    it("keeps different encodings of one base font separate", async function () {
      const second = createFont("Helvetica");
      second.set("Encoding", Name.get("WinAnsiEncoding"));
      const resources = createResources({ F1: createFont("Helvetica"), F2: second });
      const { items } = await getTextContent(
        createEvaluator(),
        "BT /F1 10 Tf 100 100 Td (A) Tj /F2 10 Tf (B) Tj ET",
        resources
      );
      expect(items.map(item => item.str)).toEqual(["A", "B"]);
      expect(items[0].fontName).not.toEqual(items[1].fontName);
    });
"""


def _font_edit(index, command):
    """Extend the donor's Python edits without adding or replacing a TOOL."""
    if index == 70:
        marker = "source = source.replace(anchor,"
        return _once(command, marker, f"addition += {_CONFIG_TEST!r}\n" + marker)
    if index == 74:
        # Undo both new changes before the donor reverts its own comparison.
        # Its existing backup/restore then puts the complete fix back.
        extra = f"""assert s.count({_FACE!r}) == s.count({_DIFFERENT!r}) == 1
s = s.replace({_FACE!r}, {_RETURN!r}).replace({_DIFFERENT!r}, {_CHANGE!r})
"""
    else:
        extra = f"""assert s.count({_RETURN!r}) == new.count({_CHANGE!r}) == 1
s = s.replace({_RETURN!r}, {_FACE!r})
new = new.replace({_CHANGE!r}, {_DIFFERENT!r})
api = Path("test/unit/api_spec.js")
text = api.read_text()
start = text.index("expect(items).toEqual([", text.index('buildGetDocumentParams("issue14755.pdf")'))
stop = text.index("\\n    }});", start)
parts = text[text.index("[", start):text.index("]);", start) + 1]
assert parts.count("jasmine.objectContaining(") == 3
parts = parts.replace("jasmine.objectContaining(", "").replace("}}),", "}},")
api.write_text(text[:start] + "const fragments = " + parts + ";" + {_MERGED!r} + text[stop:])
"""
    return _once(command, "p.write_text(", extra + "p.write_text(")


def _once(command, before, after):
    if command.count(before) != 1:
        raise ValueError("unexpected PDF reader")
    return command.replace(before, after)


def _display(command, pattern, script):
    """Filter the display only, after the real tool has saved its exit code."""
    reader, = re.findall(pattern, command)
    return _once(command, reader, reader + " | sed -E " + shlex.quote(script))


def edit(index, command):
    if index in (63, 70, 74):
        command = _font_edit(index, command)
    if index in (17, 35):
        # With pipefail the first grep (T17) and git stat (T35) stopped at
        # SIGPIPE. Preserve the observed endpoint, omitting the unexecuted && tail.
        last = "| head -5 && " if index == 17 else "| head -40 && "
        prefix, found, _ = command.partition(last)
        if not found:
            raise ValueError("unexpected PDF short circuit")
        command = prefix + last.removesuffix(" && ")
    if index in (14, 35):
        flag = "ls -ld " if index == 14 else "ls -l "
        command = _once(command, flag, flag + "--time-style='+<mtime>' ")
    if index in (23, 25):
        command = _display(command, r"\| head -40(?=;)", _NPM_LOG if index == 23 else _NPM_TIME)
    if index in (38, 42, 63, 64):
        script = _GULP if index in (38, 63) else _JASMINE
        command = _display(command, r"tail -[0-9]+ /tmp/[^ ;\n]+(?=;)", script)
    if index == 64:
        # GNU diff labels keep both names but omit the mtimes of temporary files.
        (before, after), = re.findall(r"diff -u (/tmp/[\w.-]+) (/tmp/[\w.-]+) ", command)
        command = _once(command, "diff -u ", f"diff -u --label={before} --label={after} ")
    if index in (42, 64, 69, 70, 71):
        # Reuse the observed seeds. Later filtered diagnostics did not expose a
        # seed, so run the same specs in declaration order as in T74.
        seeds = {42: 13743, 64: 67085}
        order = f"--random=true --seed={seeds[index]}" if index in seeds else "--random=false"
        cli = "node_modules/.bin/jasmine "
        if command.count(cli) != (2 if index in (70, 71) else 1):
            raise ValueError("unexpected Jasmine invocation")
        command = command.replace(cli, cli + order + " ")
    if index in (72, 73):
        command = _display(command, r"Finished in [^;\n]*?\| head -[0-9]+", _JASMINE)
    # All pipeline heads in this specific trunk read finite listings, diffs or
    # searches. Drain each to EOF, preserving the display bound and pipefail.
    # A standalone head reading a file is left intact.
    return _PIPE.sub(lambda m: "| sed -n '1," + (m[1] or "10") + "p'", command)


# The first dry run reached a previously short-circuited Jasmine command.
# Preserve that run's seed, test counts, local server and actual build log.
_PORT = r"s@^(Server running at http://127\.0\.0\.1:)[0-9]{1,5}/$@\1<port>/@"


def cli_edit(index, command):
    """The second registration also fixes lint in the three new JS fragments."""
    command = edit(index, command)
    if index == 39:
        command = _once(command, "npx jasmine ", "npx jasmine --random=true --seed=53353 ")
        command = _display(command, r"tail -40 /tmp/jasmine-eval\.log(?=;)", _JASMINE)
    if index in (39, 42, 64):
        command = _once(command, shlex.quote(_JASMINE), shlex.quote(_JASMINE + "; " + _PORT))
    if index in (63, 74):
        # Match the donor's indentation when inserting and reverting the patch.
        face = _FACE.replace('key => ["Type", "Subtype", "BaseFont"].includes(key))',
                             'key =>\n            ["Type", "Subtype", "BaseFont"].includes(key)\n          )')
        condition = _DIFFERENT.replace("\n  ", "\n")
        command = command.replace(repr(_FACE), repr(face)).replace(repr(_DIFFERENT), repr(condition))
    if index == 70:
        test = _CONFIG_TEST.lstrip("\n").replace('{ F1: createFont("Helvetica"), F2: second }',
                                                '{\n        F1: createFont("Helvetica"),\n        F2: second,\n      }')
        command = _once(command, repr(_CONFIG_TEST), repr(test + "\n"))
    return command
