"""What is read out of a command that never ran, for the user who would otherwise be told nothing (``core.words_of_a_command``)."""
import time

import pytest

from core.words_of_a_command import said_in


def _heredoc(words, to='main/1'):
    return f"vibe send {to} <<'M'\n{words}\nM"


HI = "'Hi' | vibe send main/1"


@pytest.mark.parametrize('command, said', [
    (_heredoc('Hi'), 'Hi'), ("@'\n你好\n二\n'@ | vibe send main/1", '你好\n二'), ("vibe send main/1 @'\nHi\n'@", 'Hi'), ("vibe send main/1 @'\r\nOne.\r\nTwo.\r\n'@\r\n", 'One.\nTwo.'),
    (_heredoc('One.\r\nTwo.\r'), 'One.\nTwo.'), (HI, 'Hi'), ("'It''s 6.' | vibe send main/1", "It's 6."),
    ("echo 'Hi' | vibe send main/1", 'Hi'), ('"D 盘还剩 40 GB。" | vibe send main/1', 'D 盘还剩 40 GB。'), ("'One.\nTwo.' | vibe send main/1", 'One.\nTwo.'), (HI + ' 2>&1', 'Hi'), (HI + ' > /dev/null 2>&1 || true', 'Hi'), (HI + ' | Out-Null', 'Hi'),
    # Nothing in front of them that they could be about.
    ("cd C:/shop; " + HI, 'Hi'), ("cd '/a b' && " + _heredoc('Hi'), 'Hi'), ("# say it\r\n\r\n  " + HI, 'Hi'), ("$x = 6\n" + HI, 'Hi'), ("export A='b c'\n" + _heredoc('Hi'), 'Hi'),
    ("$OutputEncoding = [Text.UTF8Encoding]::new(); @'\nHi\n'@ | vibe send main/1", 'Hi'),
    ("[Console]::OutputEncoding = $OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n" + HI, 'Hi'),
    # What stands behind them they were not about.
    (_heredoc('I begin.') + '\nnpm run deploy', 'I begin.'),
])
def test_words_that_stand_alone_are_read_as_they_stand(command, said):
    assert said_in(command) == [('main/1', said)]


@pytest.mark.parametrize('command', [
    # Behind work that never ran: "Deployed, it is live." was shown, and nothing had been deployed.
    'npm run deploy && ' + _heredoc('Deployed.'), 'npm run deploy; ' + HI, _heredoc('I begin.') + '\nnpm run deploy && ' + _heredoc('Deployed.'), '$x = make; ' + HI, 'x=$(make); ' + _heredoc('Built.'),
    '$x = (make); ' + HI, 'X=1 make\n' + _heredoc('Built.'), 'cd $(make) && ' + _heredoc('Built.'), "true || " + HI,
    "if (Test-Path x) { 'It worked.' | vibe send main/1 } else { 'It failed.' | vibe send main/1 }",
    *(f"{work}; {HI}" for work in ('$null = [IO.File]::Delete($p)', '$null = [System.IO.Directory]::CreateDirectory($d)', '$a = [Diagnostics.Process]::Start($p)',
                                   '$w = [IO.StreamWriter]::new($p)')),
    # The shell gives it another text than this one.
    "echo 'A draft' | vibe send main/1 < final.txt", "echo 'A draft' | vibe send main/1 2>&1 < final.txt", "vibe send main/1 < final.txt <<'M'\nA draft\nM",
    # Written another way it is one all the same.
    "'Hi' | vibe  send main/1", "'Hi' | ./vibe.exe send main/1", "'Hi' | & 'C:/a b/vibe' send main/1", "'Hi' | vibe \\\n  send main/1", HI + "\n'Hi' | vibe  send main/1",
    # What stands behind the text changes it.
    "vibe send main/1 @'\nThere are {0} GB left.\n'@ -f $free", "vibe send main/1 (@'\nThere are {0} GB left.\n'@ -f $free)", "vibe send main/1 (@'\nThere are {0} GB left.\n'@\n-f $free)", "vibe send main/1 @'\nIt is NN.\n'@.Replace('NN', $n)",
    # Two texts are not one.
    "$private = @'\nFor me alone.\n'@\n@'\nHi\n'@ | vibe send main/1", "@'\nFor me alone.\n'@\n@'\nHi\n'@ | vibe send main/1",
    # An example, or a brief for somebody else.
    "cat > notes.md <<'EOF'\n" + _heredoc('your words') + '\nEOF', "vibe watch add -- " + _heredoc('Hi'),
    # A shell would have put something else there, or it is a piece of something longer.
    'vibe send main/1 <<M\nHi $x\nM', '"It is $x." | vibe send main/1', '"One`nTwo" | vibe send main/1', '"C:\\shop" | vibe send main/1', "$x + 'b' | vibe send main/1",
    "$x -replace 'a','b' | vibe send main/1", "'One.',\n'Two.' | vibe send main/1", "('a' + 'b') | vibe send main/1", "'a'.ToUpper() | vibe send main/1", "'a' | Out-String | vibe send main/1",
    "& 'C:/shop/report.exe' | vibe send main/1", "cd C:/shop; & 'C:/x y/report.exe' | vibe send main/1", "Get-Content 'a.txt' | vibe send main/1",
    # What stands there belongs to an option, or something changes it.
    "vibe send main/1 --todo 'a or b'", "vibe send --subject 'x' main/1", "vibe send --todo 'a' main/1 'Hi'", "vibe send main/1 'Hi' 'you'", "vibe send main/1 'It is ' + $x", "vibe send main/1 'It is {0}' -f $x",
    "vibe send main/1 'Hi'.ToUpper()", 'vibe send main/1 "Hi"', "vibe send $to 'Hi'", 'vibe send --react 👍 main/1', 'vibe send main/1 --text-file a.md',
])
def test_of_a_command_that_is_not_read_as_a_whole_nothing_is(command):
    assert said_in(command) is None


def test_a_wait_in_front_of_them_is_no_work():
    """As Opus 5.6 and Gemini 4 Neon wrote their second try behind a restart."""
    for wait in ('sleep 5; ', 'sleep 1 && ', 'sleep 5\n', '\n  sleep 0.5 ;', 'sleep 2\r\n'):
        for send in (_heredoc('Hi'), HI, 'cd /a && ' + HI):
            assert said_in(wait + send, ran=True) == [('main/1', 'Hi')]
            assert said_in(wait + send) is None  # It never began, and nobody waited: "Time is up" was not true.
    for other in ('sleep 5; npm run deploy && ', 'npm run deploy; sleep 5; ', 'sleep 5; sleep 5; ', 'sleep $n; ', 'sleep 5 || ', 'sleep 5 & ', 'sleep 5 | ', 'sleep 5 ', 'sleep; ', 'sleep 5 $(make); '):
        assert said_in(other + HI, ran=True) is None
    assert said_in(HI + '; sleep 5; ' + HI, ran=True) is None
    assert said_in('sleep 5; npm run deploy', ran=True) == []


def test_whom_the_words_were_for():
    assert said_in('npm run deploy') == []
    assert said_in("vibe send main/1 'Hi'") == said_in("vibe send --urgent main/1 'Hi'") == [('main/1', 'Hi')] and said_in("cd /a; vibe send main 'It''s 6.\nBye.'; ls") == [('main', "It's 6.\nBye.")]
    assert said_in("vibe send --edit main/3 'Hi'") == said_in("vibe send --todo main 'Hi'") == [(None, 'Hi')]
    assert said_in(_heredoc('A') + '\n' + _heredoc('B', 'product')) == [('main/1', 'A'), ('product', 'B')]
    for to in ('--file a.png main/1', "--todo 'a or b' main/1", "main/1 --todo 'a or b' --urgent", '--file=a.png main/1', '--subject x --from me main/1'):
        assert said_in(_heredoc('Hi', to)) == [('main/1', 'Hi')]
    # A change, or something for later: nothing new for him now.
    for to in ('--edit main/3', 'main/3 --edit', '--done main/3', '--when next main', '--when=later main', "main 'x"):
        assert said_in(_heredoc('Hi', to)) == [(None, 'Hi')]


def test_a_long_command_costs_nothing():
    began = time.monotonic()
    for long in ("'" * 60000, "'a\n" * 20000, '\n' * 60000 + 'x', 'vibe send ' + 'a ' * 30000, "'x' " * 20000 + '| n', "@'\n" * 20000, "@'\n" + 'a\n' * 30000, 'x=1;' * 20000, '# a\n' * 20000 + 'vibe send', '$a = ' * 20000, 'vibe' * 20000, "'x' | vibe send a" + ' >b' * 20000, 'vibe send ' + '--a ' * 20000, "vibe send a '" + 'b' * 60000):
        said_in(long)
        said_in('sleep 1;' + long, ran=True)
    assert time.monotonic() - began < 2
