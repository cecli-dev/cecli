"""Tests for the POSIX-ish shell lexer."""

from cecli.helpers.approvals.shell.lexer import tokenize


def test_simple_words_and_eof():
    tokens = tokenize("ls -la file.txt")

    assert [token.kind for token in tokens] == ["word", "word", "word", "eof"]
    assert [token.value for token in tokens[:3]] == ["ls", "-la", "file.txt"]
    assert tokens[-1].value == ""


def test_operators():
    tokens = tokenize("a; b && c || d | e & f")
    operators = [token.value for token in tokens if token.kind == "op"]

    assert operators == [";", "&&", "||", "|", "&"]


def test_newlines_and_parens():
    tokens = tokenize("(a)\n(b)")

    assert [token.kind for token in tokens] == [
        "lparen",
        "word",
        "rparen",
        "newline",
        "lparen",
        "word",
        "rparen",
        "eof",
    ]


def test_single_quotes_are_literal():
    word = _first_word("'a $HOME * b'")

    assert word.value == "a $HOME * b"
    assert word.raw == "'a $HOME * b'"
    assert word.quoted is True
    assert word.dynamic is False
    assert word.glob is False


def test_double_quotes_keep_expansions():
    word = _first_word('"$HOME/*"')

    assert word.value == "$HOME/*"
    assert word.raw == '"$HOME/*"'
    assert word.quoted is True
    assert word.dynamic is True
    assert word.glob is False


def test_braced_and_special_parameters_are_dynamic():
    words = _words("${FOO} $1 $? $$ $#")

    assert [word.value for word in words] == ["${FOO}", "$1", "$?", "$$", "$#"]
    assert all(word.dynamic for word in words)


def test_backslash_escapes():
    word = _first_word("a\\ b\\*")

    assert word.value == "a b*"
    assert word.raw == "a\\ b\\*"
    assert word.quoted is True
    assert word.glob is False


def test_double_quote_escapes():
    word = _first_word('"a\\"b\\$c"')

    assert word.value == 'a"b$c'
    assert word.dynamic is False


def test_concatenated_parts_form_one_word():
    word = _first_word("pre'mid'\"post\"$X")

    assert word.value == "premidpost$X"
    assert word.raw == "pre'mid'\"post\"$X"
    assert word.quoted is True
    assert word.dynamic is True


def test_quoted_empty_word_is_kept():
    word = _first_word("''")

    assert word.value == ""
    assert word.quoted is True


def test_globs_only_when_unquoted():
    words = _words("*.py '*.py' a?b [ab] \"*\"")

    assert [word.glob for word in words] == [True, False, True, True, False]


def test_output_redirect():
    tokens = tokenize("echo hi > out")
    redirect = tokens[2].redirect

    assert tokens[2].kind == "redir"
    assert redirect.op == ">"
    assert redirect.target.value == "out"


def test_append_redirect():
    redirect = _first_redirect("echo hi >> log")

    assert redirect.op == ">>"
    assert redirect.target.value == "log"


def test_fd_duplication_redirect_has_no_target():
    tokens = tokenize("make 2>&1")
    redirect = tokens[1].redirect

    assert tokens[1].kind == "redir"
    assert redirect.op == "2>&1"
    assert redirect.target is None


def test_stderr_and_both_stream_redirects():
    redirects = _redirects("cmd 2> err &> all")

    assert [(redirect.op, redirect.target.value) for redirect in redirects] == [
        ("2>", "err"),
        ("&>", "all"),
    ]


def test_input_and_here_string_redirects():
    redirects = _redirects("cmd < in <<< data")

    assert [redirect.op for redirect in redirects] == ["<", "<<<"]
    assert [redirect.target.value for redirect in redirects] == ["in", "data"]


def test_leading_redirect():
    tokens = tokenize("> out echo hi")

    assert tokens[0].kind == "redir"
    assert tokens[0].redirect.target.value == "out"
    assert [token.value for token in tokens[1:3]] == ["echo", "hi"]


def test_command_substitution():
    word = _first_word("$(cat file)")

    assert word.value == "$(cat file)"
    assert word.dynamic is True
    assert word.substitution == "cat file"


def test_command_substitution_nested_parens():
    word = _first_word("$(echo $(date))")

    assert word.substitution == "echo $(date)"
    assert word.value == "$(echo $(date))"


def test_command_substitution_with_quotes():
    word = _first_word("$(echo ')' \"a)\")")

    assert word.substitution == "echo ')' \"a)\""


def test_backtick_substitution():
    word = _first_word("`date`")

    assert word.dynamic is True
    assert word.substitution == "date"
    assert word.value == "`date`"


def test_substitution_inside_double_quotes():
    word = _first_word('"$(whoami)"')

    assert word.dynamic is True
    assert word.substitution == "whoami"


def test_heredoc_body_is_skipped():
    tokens = tokenize("cat <<EOF\nsecret body\nEOF\necho done")
    words = [token.value for token in tokens if token.kind == "word"]

    assert words == ["cat", "echo", "done"]
    assert tokens[1].redirect.op == "<<"
    assert tokens[1].redirect.target.value == "EOF"


def test_heredoc_dash_strips_tabs():
    tokens = tokenize("cat <<-'EOF'\n\tbody\n\tEOF\necho done")
    words = [token.value for token in tokens if token.kind == "word"]

    assert words == ["cat", "echo", "done"]


def test_unterminated_heredoc_does_not_loop():
    tokens = tokenize("cat <<EOF\nno terminator")

    assert [token.value for token in tokens if token.kind == "word"] == ["cat"]


def test_comments_are_skipped():
    tokens = tokenize("echo hi # not a word")

    assert [token.value for token in tokens if token.kind == "word"] == ["echo", "hi"]


def test_hash_inside_word_is_literal():
    word = _first_word("a#b")

    assert word.value == "a#b"


def test_unterminated_single_quote_returns_partial_word():
    tokens = tokenize("echo 'abc")

    assert tokens[1].kind == "word"
    assert tokens[1].word.value == "abc"
    assert tokens[1].word.quoted is True


def test_unterminated_substitution_returns_partial_word():
    tokens = tokenize("echo $(ls")
    word = tokens[1].word

    assert word.dynamic is True
    assert word.substitution == "ls"
    assert word.value == "$(ls"


def test_line_continuation_joins_word():
    word = _first_word("a\\\nb")

    assert word.value == "ab"


def test_empty_source_yields_only_eof():
    tokens = tokenize("")

    assert [token.kind for token in tokens] == ["eof"]


def test_whitespace_only_source():
    tokens = tokenize("   \t ")

    assert [token.kind for token in tokens] == ["eof"]


def _first_word(source):
    return _words(source)[0]


def _words(source):
    return [token.word for token in tokenize(source) if token.kind == "word"]


def _redirects(source):
    return [token.redirect for token in tokenize(source) if token.kind == "redir"]


def _first_redirect(source):
    return _redirects(source)[0]
