"""The shapes a `vault set` is typed in, with made-up values that carry MARK or are CODE, which nothing else does."""

MARK = "zq"
CODE = "ZQSWY3DPEHPK3PXP"  # looks like a two-step sign-in key

# In neither accepted form (one word, or one quoted text, alone on the line): refused, and all after it goes.
REFUSED = {
    "a name with a space": "vault set MY KEY zqhunter2",
    "a quoted name with a space": 'vault set "MY KEY" zqhunter2',
    "several words": "vault set KEY zqtwo words zqhere",
    "a straight quote never closed": 'vault set KEY "zqabc zqdef',
    "a curly quote never closed": "vault set KEY “zqabc zqdef",
    "a single quote never closed": "vault set KEY 'zqabc zqdef",
    "a backtick never closed": "vault set KEY `zqabc zqdef",
    "a quote never closed, over lines": 'vault set KEY "zqabc\nzqdef zqghi',
    "text joined to a closed quote": 'vault set KEY "zqabc"zqdef zqghi',
    "a quote inside the quotes": 'vault set KEY "zqabc" zqdef" zqghi',
    "no name": "vault set “zqmy pass zqphrase”",
    "the value on the next line": "vault set KEY\nzqhunter2 zqtail",
    "the name on the next line": "vault set\nKEY zqhunter2 zqtail",
    "a no-break space": "vault set KEY zqhunter2 zqtail",
    "a wide space": "vault set KEY zqhunter2　zqtail",
    "a zero-width space": "vault​set KEY zqhunter2​zqtail",
    "an equals sign": "vault set KEY = zqone zqtwo",
    "a private key": "vault set KEY -----BEGIN PRIVATE KEY-----\nzqAAAA\nzqBBBB\n-----END PRIVATE KEY-----",
    "after other words": "please vault set thing zqhunter2 zqtail",
    "words after a quoted text": 'vault set KEY "zqabc" and zqmore',
    "JSON in quotes": 'vault set KEY "{"a": "zqone",\n"b": "zqtwo",\n"c": "zqthree"\n}"',
    "JSON in single quotes": "vault set KEY '{\"a\": \"it's zqone\",\n\"b\": \"zqtwo\"\n}'",
    "JSON without quotes": 'vault set KEY {\n"a": "zqone",\n"b": "zqtwo"\n}',
    "JSON on one line": 'vault set KEY {"a":"zqone"}',
    "a list": "vault set KEY [\nzqone\n]",
    "a text closed by its own apostrophe": "vault set KEY \u2018zqit\u2019s one\nzqtwo\u2019",
    "one word a line": "vault set KEY zqAAAA1\nzqBBBB2\nzqCCCC3",
    "a quote closed too early": 'vault set KEY "zqone"\nzqtwo"',
    "bold": "**vault set** KEY zqone",
    "one star": "*vault set* KEY zqone",
    "underscores": "__vault set__ KEY zqone",
    "struck out": "~~vault set~~ KEY zqone",
    "as code": "`vault set` KEY zqone",
    "hidden": "||vault set KEY zqone zqtwo||",
    "a colon": "vault set: KEY zqone",
    "a list item": "1. vault set KEY zqone zqtwo",
    "a password in a sentence": "please vault set password zqcorrect zqhorse",
    "my password in a sentence": "please vault set my password zqcorrect zqhorse",
    "no name, one word": "vault set zqhunter2",
    "a code in capitals where the name belongs": f"vault set {CODE}",
    "such a code in a sentence": f"please vault set {CODE}",
    "a password named late in a sentence": "please vault set the zqhome wifi password zqcorrect",
    "a second command in a sentence": "the vault set command is vault set zqthing zqword",
    "two lines": "vault\nset KEY zqone zqtwo",
    "a comma after set": "vault set, KEY zqone zqtwo",
    "an equals sign after set": "vault set=KEY zqone zqtwo",
    "a quoted text right after set, in a sentence": 'please vault set:"zqcorrect zqhorse zqbattery"',
    "a quoted name right after set": 'vault set:"KEY" "zqtwo zqwords"',
    "a curly quote right after set": "please vault set,\u201czqcorrect zqhorse\u201d",
    "a name and a value under a question": "can you do a vault set?\nOPENAI_API_KEY zqword",
    "an equals sign after the name, in a sentence": "please vault set thing = zqplain",
    "a name and a value on two lines of their own": "please vault set\nthing\nzq-9_x",
    "an assignment under a question": 'can you do a vault set?\nmykey = "zqone zqtwo"',
    "a command begun at the end of a sentence about it": "the vault set command opens the vault\nset KEY zqone zqtwo",
    "no name, an equals sign": "vault set = zqhunter2",
    "behind an answer of ours": "vault set KEY [STORED-IN-KEYCHAIN] zqnew",
    "behind something like one": "vault set KEY [vault: ] zqnew",
    "a zero-width joiner": "vault set\u200cKEY zqone zqtwo",
    "a soft hyphen": "vault set\u00adKEY zqone zqtwo",
    "a direction mark": "vault\u200fset KEY zqone zqtwo",
    "Chinese right before it": "请vault set OPENAI_API_KEY zqhunter2 zqtail",
    "Japanese right before it": "これをvault set KEY zqone zqtwo",
    "Korean right before it": "이것을vault set KEY zqone zqtwo",
    "Chinese right after it": "请vault set密码 zqone",
    "Chinese right after the value": "请vault set KEY zqone谢谢",
    "Japanese right after the value": "vault set KEY zqoneお願いします",
    "Korean right after the value": "vault set KEY zqone입니다",
    "a Chinese full stop after the value": "请vault set KEY zqone。",
    "Chinese for the name": "请vault set 密码 zqone",
    "a password in a Chinese sentence": "请 vault set wifi 密码是zqone",
    "a password in a Japanese sentence": "次の vault set wifi パスワードはzqone",
    "a password in a Korean sentence": "이것 vault set wifi 비밀번호는zqone",
    "Chinese between the name and the value": "vault set KEY为zqone",
    "a full-width colon": "请vault set：KEY：zqone",
    "a full-width equals sign": "vault set　KEY＝zqone　zqtwo",
    "full-width letters": "请ＶＡＵＬＴ　ｓｅｔ KEY zqone zqtwo",
    "corner quotes never closed": "请vault set KEY 「zqone zqtwo",
    "corner quotes in the name's place": "vault set「zqone zqtwo」",
    "a hyphen, as a slash command": "/vault-set KEY zqone zqtwo",
    "a hyphen": "vault-set KEY zqone zqtwo",
    "a hyphen behind Chinese": "请vault-set KEY zqone zqtwo",
    "a colon between the words": "vault: set KEY zqone zqtwo",
    "a full-width colon between the words": "vault：set KEY zqone zqtwo",
    "a blank letter": "vault set KEY\u3164zqone zqtwo",
}
# With the accepted ones, for a way in that stores none of them.
SHAPES = {**REFUSED, "one word": "vault set KEY zqhunter2", "one quoted text": 'vault set KEY "zqmy pass phrase"',
          "a curly quoted text": "vault set KEY \u201czqmy pass phrase\u201d"}


def lines_the_grammar_finds(count=3000):
    """Random lines around the two words, of those only the ones the grammar takes for the command."""
    import random
    from vault_set_grammar import names_the_command
    pick = random.Random(5).choice
    odd = ["", "", " ", "\n", "-", ":", "*", "_", "`", "\u200b", "\u200d", "\u00ad", "\u3000", "\u00a0", "\u202e", "\ufe0f", "\u3164", "\u0301",
           "\u030c", "\u20dd", "\uff1a", "\uff0d", "\u8bf7", "\u3092", "\uc744", "\u300d", "\u201c", "\u0444", "\u00e9", "\U0001f511", "/", "."]
    vault, sets = ["vault", "Vault", "VAULT", "\uff36\uff21\uff35\uff2c\uff34", "\uff56ault"], ["set", "SET", "\uff53\uff45\uff54", "\u017fet"]
    found = set()
    while len(found) < count:
        line = "".join([pick(odd), pick(odd), pick(vault), pick(odd), pick(odd), pick(odd), pick(sets), pick(odd), pick(odd), "KEY zqword"])
        if names_the_command(line):
            found.add(line)
    return sorted(found)


if __name__ == "__main__":  # for the TypeScript tests
    import json
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
    from task_body_guard import clean_vault
    json.dump({"shapes": [[text, clean_vault(text)] for text in SHAPES.values()], "lines": lines_the_grammar_finds()}, sys.stdout)
