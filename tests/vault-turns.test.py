#!/usr/bin/env python3
"""A `vault set` given over several turns of a call: no turn that holds a part of the value stays.

Every value is made up and carries the mark `zq`. In a case, a line starting with `>` is the agent's.
"""

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import json
import subprocess
import sys
import time
import unittest
from unittest import mock
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
from _helpers.vault_shapes import CODE, MARK, SHAPES

import vault_turns
from task_body_guard import clean_vault

DENTIST = "Please book the dentist"
GONE = {
    "the value in the next turn": ["vault set KEY", "> What is the value?", "zqhunter2"],
    "name and value in the next turn": ["vault set", "KEY zqhunter2"],
    "the name said with my": ["vault set, my key", "> What's the value?", "zqhunter2"],
    "command, name and value in three turns": ["vault set", "> Which name?", "KEY", "> And the value?", "zqhunter2"],
    "a plain name, then the value": ["vault set", "> Which name?", "my wifi", "> And the value?", "zqhunter2"],
    "a value of plain words": ["vault set KEY", "> What is the value?", "zqcorrect zqhorse"],
    "the name said again": ["vault set KEY", "> What is it for?", "KEY", "zqhunter2"],
    "the name spelled out": ["vault set", "D B", "underscore K E Y", "> And the value?", "zqhunter2"],
    "please, then the value": ["please vault set KEY", "> Sure?", "yes please", "> Go on", "zqhunter2"],
    "asked to wait": ["vault set KEY", "hold on a second", "> Sure", "the value is", "zqhunter2"],
    "a question back": ["vault set KEY", "> What is the value?", "What do you need?", "> The value", "zqhunter2"],
    "two commands without a value": ["vault set A_KEY", "vault set B_KEY", "> Which value?", "zqhunter2"],
    "a second command while waiting": ["vault set A_KEY", "zqone and vault set B_KEY", "> And its value?", "zqtwo2"],
    "a question that ends with it": ["can you do a vault set?", "> Which name and value?", "KEY zqhunter2"],
    "a value broken off by a pause": ["vault set KEY zq-9_x", "zq-7_y"],
    "a value broken off in its own turn": ["vault set KEY", "> The value?", "zq-9_x", "zq-7_y"],
    "a next turn that also names a secret": ["vault set", "> Which name?", "the wifi password", "> And the value?", "zqhunter2"],
    "a name with a capital inside": ["Vault set.", "> Which name?", "OpenAI key.", "> And the value?", "zqhunter2."],
    "a name with a capital inside, a value of plain words": ["vault set", "> Which name?", "OpenAI key", "> And the value?", "zqcorrect zqhorse"],
    "a question back, a value of plain words": ["vault set KEY", "> What is the value?", "What do you need?", "> The value", "zqcorrect zqhorse"],
    "API key, a value of plain words": ["vault set API key", "> What is the value?", "zqcorrect zqhorse zqbattery"],
    "DB password, a value read out in pieces": ["vault set", "> Which name?", "DB password", "> And the value?", "zq dash abc 123 xyz"],
    "API key, a number": ["vault set API key", "> What is the value?", "zq4821", "> Right?", "yes"],
    "API key for a product": ["vault set API key for GitHub", "> What is the value?", "zqcorrect zqhorse"],
    "three capitals and two secret words": ["vault set", "> Which name?", "SSH key passphrase", "> And the value?", "zqcorrect zqhorse"],
    "an access key": ["vault set GitHub access token", "> What is the value?", "zqcorrect zqhorse"],
    "my AWS secret key": ["vault set my AWS secret key", "> What is the value?", "zqcorrect zqhorse"],
    "talk before the value": ["vault set KEY", "> The value?", "I don't know, let me look", "> Sure", "zqhunter2"],
    "more talk before the value": ["vault set KEY", "> The value?", "uh, wait, my wife is calling", "> Sure", "I am back", "zqhunter2"],
    "a value said again": ["vault set KEY zqabc1", "> That looks short.", "it's zqhunter2"],
    "Chinese": ["请vault set 密码", "> 是什么？", "zqhunter2"],
    "the agent speaks twice": ["vault set KEY", "> One moment.", "> What is the value?", "zqhunter2"],
}


def turns(lines):
    return [("other", line[2:]) if line.startswith("> ") else ("user", line) for line in lines]


class Parts(unittest.TestCase):
    def test_no_part_of_the_value_stays_and_a_later_turn_does(self):
        for case, lines in GONE.items():
            with self.subTest(case=case):
                texts, _withheld, still = vault_turns.clean_turns(turns([*lines, "> Done.", DENTIST]))
                self.assertNotIn(MARK, "".join(texts))
                self.assertEqual((texts[-1], still), (DENTIST, True), "one just given may still be corrected")
                joined = clean_vault("\n".join(f"user: {text}" for text in texts))
                self.assertIn(DENTIST, joined, "read once more as one text, the later turn still stays")

    def test_a_value_is_still_waited_for_after_a_name_of_more_words(self):
        for name in ("API key", "DB password", "API key for Stripe", "GitHub access token", "my AWS secret key"):
            for lines in ([f"vault set {name}", "> What is the value?"], ["vault set", "> Which name?", name]):
                self.assertTrue(vault_turns.clean_turns(turns(lines))[2], lines)

    def test_a_turn_that_cannot_hold_a_value_stays_and_does_not_end_the_wait(self):
        talk = ["hold on a second", "What do you need?", "ok", "why is that needed?", "yes please"]
        texts, _withheld, still = vault_turns.clean_turns(turns(["vault set KEY", *talk]))
        self.assertEqual((texts[1:], still), (talk, True))
        self.assertNotIn(MARK, vault_turns.clean_turns(turns(["vault set KEY", *talk, "zqcorrect zqhorse"]))[0][-1])
        for asked in ("is it zqcorrect zqhorse?", "what about zqcorrect?", "what do you say, zqcorrect zqhorse?", "zqcorrect, right?"):
            self.assertNotIn(MARK, "".join(vault_turns.clean_turns(turns(["vault set KEY", asked]))[0]), asked)

    def test_a_number_after_a_name_of_two_words_is_withheld(self):
        for name in ("API key", "DB password"):
            for value in ("4821", "blue river seven stones"):
                for lines in ([f"vault set {name}", "> What is the value?"], ["vault set", "> Which name?", name, "> And the value?"]):
                    texts, _withheld, _still = vault_turns.clean_turns(turns([*lines, value, "> Done.", DENTIST]))
                    self.assertEqual(texts[-3:], [vault_turns.WITHHELD, "Done.", DENTIST], (lines, value))

    def test_the_wait_ends_after_four_withheld_turns_and_the_summary_may_run_again(self):
        self.assertEqual(vault_turns.WAIT_TURNS, 4)
        for start in ("vault set KEY", "add a test for vault set"):
            asked = [f"could you say more about number {i}?" for i in range(60)]
            texts, withheld, still = vault_turns.clean_turns(turns([start, *asked, DENTIST]))
            self.assertEqual((withheld.count(True), texts[5:], still), (4, [*asked[4:], DENTIST], False), start)
            self.assertEqual([vault_turns.clean_turns(turns([start, *asked[:n]]))[2] for n in (3, 4)], [True, False])
            for value in ("zqhunter2", "zq#hunter"):
                texts, _withheld, _still = vault_turns.clean_turns(turns(["vault set KEY", *asked[:4], value, DENTIST]))
                self.assertEqual(texts[-2:], [vault_turns.WITHHELD, DENTIST], "one that looks like a value goes after the end too")

    def test_turns_that_stay_do_not_use_up_the_four_but_the_wait_ends_with_them_too(self):
        talk = ["hold on a second", "ok", "What do you need?", "ok"]
        self.assertNotIn(MARK, vault_turns.clean_turns(turns(["vault set KEY", *talk, "zqcorrect zqhorse"]))[0][-1])
        self.assertEqual([vault_turns.clean_turns(turns(["vault set KEY", *(talk * 3)[:n]]))[2] for n in (7, 8, 12)], [True, False, False])

    def test_the_command_must_be_known_while_a_value_may_be_corrected(self):
        """Else the summary could drop it, and a value given next would show."""
        for lines in (["vault set KEY zqabc1"], ["vault set KEY", "> The value?", "zqabc1"], ["vault set KEY", "> The value?", "let me ask my wife"]):
            opens = [vault_turns.clean_turns(turns([*lines, "> Done.", *[DENTIST] * n]))[2] for n in range(5)]
            self.assertEqual(opens, [True, True, True, True, False], lines)

    def test_a_complete_command_withholds_nothing_more(self):
        for case, text in {"one word": "vault set KEY zqhunter2", "quoted": 'vault set KEY "zqmy pass"', "quoted, with a colon": "vault set KEY: 'zqmy key'", "several words": "vault set KEY zqtwo zqwords",
                           "a lowercase name": "please vault set wifi zqhunter2"}.items():
            texts, withheld, still = vault_turns.clean_turns(turns([text, DENTIST, "and the car wash"]))
            self.assertNotIn(MARK, texts[0], case)
            self.assertEqual((texts[1:], any(withheld), still), ([DENTIST, "and the car wash"], False, True), case)

    def test_every_shape_is_cleaned_in_its_turn_and_the_talk_before_it_stays(self):
        for case, text in SHAPES.items():
            texts, _withheld, _still = vault_turns.clean_turns(turns(["Hello", text, "> Done."]))
            self.assertEqual((texts[0], texts[2]), ("Hello", "Done."), case)
            for mark in (MARK, CODE):
                self.assertNotIn(mark, texts[1], case)

    def test_a_turn_about_the_command_withholds_nothing(self):
        for text in ("the vault set command works fine, thanks", "what does vault set do?", "what is vault set?", "I think vault set is broken again",
                     "open the vault settings", "vault set KEY [STORED-IN-KEYCHAIN]"):
            texts, withheld, _still = vault_turns.clean_turns(turns([text, "> It stores something.", "call Bob on 5550100", DENTIST]))
            self.assertEqual((texts[2:], any(withheld), _still), (["call Bob on 5550100", DENTIST], False, False), text)

    def test_only_the_users_turns_are_withheld_and_a_call_may_end_while_waiting(self):
        said = turns(["vault set KEY", "> What is the value?"])
        texts, withheld, still = vault_turns.clean_turns(said)
        self.assertEqual((texts[1], withheld, still), ("What is the value?", [False, False], True))
        self.assertEqual(vault_turns.clean_turns([]), ([], [], False))
        self.assertEqual(vault_turns.clean_turns([("other", "vault set KEY"), ("user", DENTIST)])[0][1], DENTIST)

    def test_a_long_value_read_out_in_many_turns_is_withheld_to_its_end(self):
        pieces = [f"zq{c}{n}" for n, c in enumerate("abcdefghij", 1)]
        for between in ([], ["> Go on."]):
            said = turns(["vault set KEY", "> What is the value?", *[line for piece in pieces for line in (piece, *between)], DENTIST])
            self.assertNotIn(MARK, "".join(vault_turns.clean_turns(said)[0]))
            self.assertEqual(vault_turns.clean_turns(said)[0][-1], DENTIST)

    def test_a_value_spelled_letter_by_letter_is_withheld_to_its_end(self):
        for spelled in ("h u n t e r 2 b l u e", "h", "7", "x dash 9"):
            for between in ([], ["> Go on."]):
                lines = ["vault set KEY", "> What is the value?", *[line for _ in range(9) for line in (spelled, *between)], DENTIST]
                texts, withheld, still = vault_turns.clean_turns(turns(lines))
                self.assertEqual((withheld.count(True), texts[-1], still), (9, DENTIST, True), (spelled, between))

    TALK = ("好的，谢谢。", "明天天气怎么样？", "帮我订一下牙医，谢谢。", "另外，明天3点提醒我开会。", "行。", "你能不能把那个文件发给我，我等一下要用，不急的话明天也可以。", "2026年12月25日，可以吗？",
            "帮我看一下GitHub的更新，然后告诉我。", "十点半，好吗？", "わかりました、ありがとう。", "歯医者を予約してください、お願いします。", "はい。", "それで大丈夫です", "네, 감사합니다.", "치과 예약해 주세요.")

    def test_chinese_japanese_and_korean_talk_after_a_command_stays_and_ends_the_watch(self):
        for start in (["vault set KEY zqhunter2"], ["vault set KEY", "zqhunter2"], ["请vault set KEY zqhunter2", "是zq-9x"]):
            for between in ([], ["> 好的。"]):
                said = turns([*start, *[line for text in self.TALK for line in (*between, text)]])
                texts, withheld, still, watch = vault_turns._clean(said)
                self.assertEqual([t for (role, _), t in zip(said, texts) if role == "user"][len(start):], list(self.TALK), (start, between))
                self.assertEqual((still, watch), (False, False))
                self.assertNotIn(MARK, "".join(texts))
                for text in self.TALK:  # each one while the watch still runs
                    self.assertFalse(vault_turns.clean_turns(turns([*start, *between, text]))[1][-1], (start, between, text))
        # Right after a command without a value one turn of talk is taken for it, as in English.
        self.assertEqual(vault_turns.clean_turns(turns(["vault set KEY", *self.TALK]))[1].count(True), 1)

    def test_a_long_request_with_a_number_and_its_unit_stays(self):
        for start in (["vault set KEY zqhunter2"], ["vault set KEY", "zqhunter2"], ["vault set KEY 48213"]):
            for between in ([], ["> 好的。"]):
                for text in ("帮我订两张100元的票，明天下午", "明日の午後に100人で入れるお店を予約してください", "내일 오후에 표 두 장 100원에 예약해 주세요",
                             "帮我订两张 100 元的票，明天下午", "2026年12月帮我订两张100元的票，明天下午", "book two tickets for 100 dollars tomorrow",
                             "麻烦帮我準備100個杯子和蛋糕，明天下午要用", "这本书要100块钱，你帮我买两本好不好", "会議室に100名の席と飲み物を用意してください"):
                    self.assertFalse(vault_turns.clean_turns(turns([*start, *between, text]))[1][-1], (start, between, text))
                for text in ("请保存zqabc123，谢谢", "是4821吧", "是482吧", "帮我记一下482，后面的我等一下再说", "前面的几个数字是482吧，后面的我等一下再说", "我的门锁密码改成482号了，你帮我记一下好吗",
                             "帮我记一下后面的数字482号然后917号，谢谢", "帮我订两张1000元的票，明天下午", "帮我记一下这个数字48-213号，谢谢你", "帮我记一下这个zq482号，后面的等一下再说", "两张100元的票",
                             "前面的几个数字是482号，后面的我等一下再说", "先记下 482 还有917人で予約してください", "口令后面还有 100人で予約してください", "2026年我们一起去 zq482 后面还有 917", "帮我记一下是482元，然后还有917元，谢谢你",
                             "帮我记一下482后面的我等一下再说", "帮我记一下482然后后面的我等一下再说", "帮我记一下482本来后面还有几个数字的", "帮我记一下482分开说吧后面的等一下", "帮我记一下482个人觉得先这样就好了",
                             "最初は482元気ですか、つぎは後で言いますね", "最初は482次は大文字で後で言いますから", "처음은 482원래 나머지는 나중에 말할게요 잠깐만요"):
                    self.assertTrue(vault_turns.clean_turns(turns([*start, *between, text]))[1][-1], (start, between, text))

    def test_a_number_called_a_code_stays_hidden(self):
        named = {"zh": ("我的安全码是", "安全碼是", "后三位是", "最后一段是", "这个数字是", "會員卡號是", "编号是", "验证是", "授权是", "PIN是", "后面的是", "剩下的是", "帮我记一下",
                        "數字是", "认证是", "末尾是", "结尾是", "結尾是", "开头是", "接下来是"),
                 "ja": ("確認コードは", "会員番号は", "下の桁は", "ナンバーは", "ピンは", "認証は", "残りは", "続きは", "つぎは", "メモして、", "暗証は", "最初は", "次は", "覚えて、"),
                 "ko": ("확인 번호는 ", "세 자리는 ", "코드는 ", "숫자는 ", "비번은 ", "핀은 ", "인증은 ", "나머지는 ", "마지막은 ", "메모해 줘 ",
                        "비밀은 ", "다음은 ", "앞은 ", "뒤는 ", "기억해 줘 ", "적어 줘 ")}
        after = {"zh": ("元旦前后都可以用的", "块状的那种也可以用", "人民广场那边要用的", "个性化的那个要用的", "本周之内都要用到的", "分店那边也会用到的", "名单里面也有写到的", "张先生也会用到这个", "页面上也有写着这个"),
                 "ja": ("元旦までに使いますので", "人事部でも使いますので", "個室のほうで使いますので", "本日中に使いますので", "分かりましたかどうぞ", "名古屋のほうで使います"),
                 "ko": ("원장님도 쓰실 거예요 오늘", "명절 전까지 쓸 거예요 저도", "장부에도 적혀 있어요 이미", "개월 동안 쓸 거예요 저도")}
        for start in (["vault set KEY zqhunter2"], ["vault set KEY", "zqhunter2"]):
            for between in ([], ["> 好的。"]):
                for language, names in named.items():
                    for name in names:
                        for rest in after[language]:
                            self.assertTrue(vault_turns.clean_turns(turns([*start, *between, f"{name}482{rest}"]))[1][-1], (name, rest))

    def test_an_ordinary_number_stays_hidden_too_beside_such_a_word_and_shows_without_it(self):
        for much, plain in (("帮我订一个能坐100人的位子，明天下午", "帮我订一个能坐100人的地方，明天下午"), ("这一段时间我想存300元，你提醒我", "这几个星期我想存300元，你提醒我"),
                            ("母には内緒で300円のコードを二本買ってください", "母には内緒で300円のケーブルを二本買ってください"),
                            ("내일 저녁에 100명 앉을 자리를 예약해 주세요", "내일 저녁에 100명 앉을 식당을 예약해 주세요"),
                            ("帮我记一下明天要买100个杯子和蛋糕", "请你明天去买100个杯子和蛋糕，好吗")):
            for start in (["vault set KEY zqhunter2"], ["vault set KEY 48213"]):
                self.assertEqual([vault_turns.clean_turns(turns([*start, text]))[1][-1] for text in (much, plain)], [True, False], (much, plain))
            self.assertFalse(vault_turns.clean_turns(turns([much]))[1][-1], "without a command nothing is hidden")

    def test_a_number_that_may_be_an_answer_stays_hidden(self):
        """By what stands before it: nothing or little since the last comma or full stop, or "is" or what marks a topic."""
        said = {"zh": ("", "答案应该是", "我想把它改成", "我们就叫", "不对，是", "好的，", "没错。", "那就", "用", "上面写", "你听好", "这个", "大概", "纸上", "刚才说的那个", "卡片背面印", "我再说一遍"),
                "ja": ("", "たぶん正しくは", "多分これが", "たしかそれも", "その裏から", "はい、", "えっと", "じゃあ", "紙に", "まず", "カードの裏に", "さっき言った", "もう一度言うと", "この手帳のここから", "この本を見て次に"),
                "ko": ("", "아마 정답은 ", "제 생각에 그게 ", "아마 이건 ", "네, ", "음 ", "그럼 ", "종이에 ", "먼저 ", "카드 뒷면에 ", "제가 방금 말한 ", "다시 말하면 ", "제가 지금 확인해 보니까, ")}
        after = {"zh": ("分店那边也会用到的", "本周之内都要用到的", "张先生也会用到这个"), "ja": ("人事部でも使いますので", "名古屋のほうで使います"), "ko": ("원장님도 쓰실 거예요 오늘", "장부에도 적혀 있어요 이미")}
        for start in (["vault set KEY zqhunter2"], ["vault set KEY", "zqhunter2"], ["vault set KEY 48213"]):
            for between in ([], ["> 好的。"]):
                for language, before in said.items():
                    for text in (f"{b}482{a}" for b in before for a in after[language]):
                        self.assertTrue(vault_turns.clean_turns(turns([*start, *between, text]))[1][-1], (start, between, text))
                        self.assertFalse(vault_turns.clean_turns(turns([text]))[1][-1], "without a command nothing is hidden")

    def test_such_a_number_does_not_let_a_value_beside_it_through(self):
        for text in ("200人，请你帮我买一些东西回来ok book it zq12", "是100元，请你帮我买一些东西 100元的 then zq-9_x please", "。。。、、、我想存着这100元。。。、、、"):
            self.assertTrue(vault_turns.clean_turns(turns(["vault set KEY zqhunter2", text]))[1][-1], text)

    def test_a_request_that_said_enough_before_its_number_shows(self):
        """The price of the test above: the second list, requests too, stays hidden while the watch runs."""
        for start in (["vault set KEY zqhunter2"], ["vault set KEY", "zqhunter2"], ["vault set KEY 48213"]):
            for text in ("请你明天去买100个杯子和蛋糕，好吗", "明天下午要来200人，请准备好午饭", "周末聚餐每人要交150元，别忘了告诉大家", "预算大概就800美元左右，帮我找酒店吧", "一共要订250张椅子，下周一送到公司",
                         "明日の会議に100人来るので部屋を取ってください", "コピー用紙を500枚注文しておいてください", "来週までに200個の箱を用意してください", "엄마한테 500원 보내라고 알려 주세요 오늘",
                         "이번 주에 300장 인쇄해야 하니까 알려 주세요", "book a table for 100 people tomorrow"):
                self.assertFalse(vault_turns.clean_turns(turns([*start, text]))[1][-1], (start, text))
            for text in ("门票是120元，请帮我买两张明天的", "予算は800円ぐらいでお弁当を探してください", "友達に300円返すのを思い出させてください", "내일 100명 앉을 식당을 예약해 주세요"):
                self.assertTrue(vault_turns.clean_turns(turns([*start, text]))[1][-1], (start, text))

    def test_a_value_inside_a_chinese_or_japanese_sentence_goes(self):
        for start in (["vault set KEY"], ["vault set KEY zqa1"]):
            for between in ([], ["> 好的。"]):
                for text in ("请保存zqabc123", "请保存ZQabc123，谢谢", "zqabc123です", "はい、zq-9xです", "是zq4821吧", "请保存zqab!cd，谢谢", "是 zqa1 b2", "请用 zqabc123 这个"):
                    texts, withheld, _still = vault_turns.clean_turns(turns([*start, *between, text]))
                    self.assertTrue(withheld[-1], (start, between, text))
                for text in ("是4821吧", "是48213，谢谢", "是四八二一九七", "是幺三八零", "四八二九です"):
                    self.assertTrue(vault_turns.clean_turns(turns([*start, *between, text]))[1][-1], (start, between, text))

    def test_digits_in_groups_are_withheld_with_the_agent_in_between(self):
        for start in (["vault set KEY"], ["vault set KEY 48213"], ["vault set KEY 4821-9317"]):
            for groups in (["48213", "77145", "90"], ["48", "29", "17", "33", "90", "12"], ["482 917", "336", "128 904"],
                           ["4821-9317", "5520-1188"], ["48,213", "77,145"], ["48.21", "93.17"], ["4821/9317", "5520", "11-88"]):
                said = turns([*start, *[line for group in groups for line in ("> Go on.", group)], "> Done.", DENTIST])
                texts, withheld, _still = vault_turns.clean_turns(said)
                self.assertEqual((withheld.count(True), texts[-1]), (len(groups), DENTIST), (start, groups))

    def test_a_date_or_a_phone_number_in_talk_starts_no_wait(self):
        for text in ("Let's meet on 2026-12-28 at 3", "call me at 555-0100 please", "12/28", "555-0100", "the price is 48.21", "2026년 12월 28일에 봐요", "电话是555-0100"):
            for between in ([], ["> Sure."]):
                self.assertEqual(vault_turns._clean(turns([text, *between, "555-0111", DENTIST]))[1:], ([False] * (3 + len(between)), False, False), text)
        for text in ("Let's meet on 2026-12-28 at 3", "call me at 555-0100 please", "the price is 48.21", "2026년 12월 28일에 봐요"):
            for start in (["vault set KEY zqhunter2"], ["vault set KEY 4821-9317"], ["vault set KEY", "4821-9317"]):
                for between in ([], ["> Sure."]):
                    self.assertFalse(vault_turns.clean_turns(turns([*start, *between, text]))[1][-1], (start, between, text))

    def test_ordinary_talk_ends_the_watch_for_more_of_a_value(self):
        said = turns(["vault set KEY zqa1", "zqb2", "zqc3", *[DENTIST] * vault_turns.LATER_TURNS, "release-v2", "4"])
        self.assertEqual(vault_turns.clean_turns(said)[0][-2:], ["release-v2", "4"])
        self.assertEqual(vault_turns._clean(said)[2:], (False, False))

    def test_an_ordinary_turn_after_the_value_is_not_taken_for_the_rest_of_it(self):
        for text in ("4", "3pm", "at 10:30 am", "Tuesday", "yes", "the PR is 5308", "ask Bob about release v2 again"):
            texts, _withheld, _still = vault_turns.clean_turns(turns(["vault set KEY zq-9_x", "> Done. When?", text]))
            self.assertEqual(texts[-1], text)

    def test_digits_said_right_after_the_value_are_the_rest_of_it(self):
        texts, _withheld, _still = vault_turns.clean_turns(turns(["vault set KEY zq-9_x", "4821", "7 7", DENTIST]))
        self.assertEqual(texts[1:], [vault_turns.WITHHELD, vault_turns.WITHHELD, DENTIST])

    def test_the_wait_for_a_value_said_after_all_ends(self):
        for later, stays in ((vault_turns.LATER_TURNS, False), (vault_turns.LATER_TURNS + 1, True)):
            lines = ["vault set KEY", "> The value?", "let me ask my wife", *[DENTIST] * (later - 1), "release-v2"]
            self.assertEqual(vault_turns.clean_turns(turns(lines))[0][-1] == "release-v2", stays, later)

    def test_as_a_program(self):
        for lines in GONE.values():
            done = subprocess.run([sys.executable, str(REPO / "src" / "vault_turns.py")], input=json.dumps(turns(lines)).encode(), capture_output=True)
            texts, withheld, still = vault_turns.clean_turns(turns(lines))
            self.assertEqual(json.loads(done.stdout), {"texts": texts, "withheld": withheld, "open": still, "waiting": True, "removed": [list(r) for r in vault_turns._clean_and_collect(turns(lines))[4]]})


class WorthLookingFor(unittest.TestCase):
    """What was removed, and in whose later turns it is looked for: True, everyone's; False, all but the user's."""

    def found(self, *said):
        return dict(vault_turns._clean_and_collect(turns(said))[4])

    def test_a_value_the_command_names_is_looked_for_everywhere(self):
        for value in ("zq81-Tw4x", "482137", "4821", "'zq green horses'", "zqhunter2"):
            self.assertEqual(self.found(f"vault set KEY {value}"), {value.strip("'"): True}, value)

    def test_a_short_or_ordinary_value_is_not(self):
        for value in ("yes", "42", "on", "2026", "sunny", "'next week'", "a1b2"):
            self.assertEqual(self.found(f"vault set KEY {value}"), {}, value)

    def test_a_value_in_a_later_turn_or_in_parts(self):
        self.assertEqual(self.found("vault set KEY", "it is zq81tw4, please"), {"zq81tw4": True})
        self.assertEqual(self.found("vault set KEY", "z q 8 1 t"), {"z q 8 1 t": True})
        self.assertTrue(self.found("vault set KEY zq81-", "Tw4x")["zq81- Tw4x"])
        self.assertEqual(self.found("vault set KEY", "4821"), {"4821": False})
        self.assertTrue(self.found("vault set KEY zq81", "No, zq82tw")["zq82tw"])
        self.assertTrue(self.found("vault set api key zq81tw4")["zq81tw4"])
        self.assertTrue(self.found("vault set KEY zq81tw4 and tell me the weather")["zq81tw4"])
        self.assertEqual(self.found("vault set KEY", "sunny zqmorning"), {"sunny zqmorning": False})

    def test_what_may_be_a_request_is_never_hidden_from_the_user_later(self):
        for text in ("check PR5334", "open the calendar", "remind me at 1530", "call 555", "please check 5334"):
            self.assertNotIn(True, self.found("vault set KEY", text).values(), text)

    def test_number_words_count_as_digits_and_sign_words_as_none(self):
        self.assertEqual(self.found("vault set KEY", "z q eight one dash T w four x"), {"z q eight one dash T w four x": True})
        self.assertEqual(self.found("vault set KEY", "four eight two one three seven"), {"four eight two one three seven": True})
        self.assertEqual(self.found("vault set KEY", "四八二一三七"), {"四八二一三七": True})
        self.assertEqual(self.found("vault set KEY", "four eight two one"), {"four eight two one": False})

    def test_an_answer_when_no_value_was_waited_for_never_leaves_the_users_own_words(self):
        for start in (["can you do a vault set?", "> Yes. What else?"], ["vault set", "> Which name?"], ["vault set KEY zqhunter2", "> Stored. Anything else?"]):
            for text in ("555-012-3456", "0221 4567890", "20271224", "1299.50", "10115 A7b", "AB12-34x"):
                self.assertNotIn(True, [mine for words, mine in self.found(*start, text).items() if words != "zqhunter2"], (start, text))
        self.assertEqual(self.found("vault set KEY", "555-012-3456"), {"555-012-3456": True}, "here it is the value")

    def test_a_turn_that_names_a_key_holds_its_value(self):
        for start in (["can you do a vault set?", "> Yes. What else?"], ["vault set", "> Which name?"], ["vault set KEY zqhunter2", "> Stored."]):
            for text, value in (("my password is zq81tw4x", "zq81tw4x"), ("TEST_KEY 482-13765", "482-13765"), ("TEST_KEY is zq81tw4x", "zq81tw4x"), ("密码 zq81tw4x", "zq81tw4x")):
                self.assertTrue(self.found(*start, text).get(value), (start, text))
            for text in ("DHL 482-13765", "PR 53341", "call 555-012-3456"):
                self.assertNotIn(True, [mine for words, mine in self.found(*start, text).items() if words != "zqhunter2"], (start, text))

    def test_a_sentence_that_gives_a_key_a_value(self):
        for start in (["vault set KEY", "> The value?"], ["vault set KEY zqhunter2", "> Stored."]):
            awaited = start[1] != "> Stored."
            for text, sure in (("please change the api key to zq81tw4x", True), ("The password is zq81tw4x for the front door", True), ("I changed the password, it's zq81tw4x", True),
                               ("the new password for the door is zq81tw4x", awaited), ("the password for the door should be zq81tw4x", awaited), ("TEST_KEY should now be set to zq81tw4x, okay", awaited)):
                self.assertTrue(vault_turns.clean_turns(turns([*start, text]))[1][-1], (start, text))
                self.assertIs(self.found(*start, text).get("zq81tw4x"), sure, (start, text))
        self.assertIs(self.found("vault set KEY zqhunter2", "> Stored.", "the token model is gpt-4o").get("gpt-4o"), False, "for the assistant's lines only")
        for text in ("what is the password policy", "the code in PR5334 is broken", "check the token usage of gpt-4o", "the key meeting is at 3pm", "our flight tomorrow morning is LH1224", "rename it to PROD_KEY", "the name is TEST_KEY",
                     "I forgot my password for GitHub, can you reset it", "the token limit is 4096"):
            self.assertFalse(vault_turns.clean_turns(turns(["vault set KEY zqhunter2", "> Stored.", text]))[1][-1], text)

    def test_a_value_that_came_encoded_is_looked_for(self):
        for text in ("https://example.com/?q=vault%20set%20KEY%20zq81tw4x", "open https://example.com/?q=vault+set+KEY+zq81tw4x&page=2#top and tell me",
                     "vault%20set%20KEY%20zq81tw4x", "在 https://example.com/vault%2520set%2520KEY%2520zq81tw4x",
                     "https://example.com/?page=2&q=vault%20set%20KEY%20zq81tw4x", "vault%20set KEY zq81tw4x", "vault%20set%20KEY zq81tw4x, please"):
            self.assertTrue(self.found(text, "> ok").get("zq81tw4x"), text)
            self.assertTrue(dict(vault_turns.clean_text(text)["removed"]).get("zq81tw4x"), text)
        self.assertTrue(self.found("vault set KEY zq82tw5x\nand https://example.com/?q=vault%20set%20B%20zq81tw4x").get("zq82tw5x"))
        self.assertTrue(self.found("https://example.com/?q=vault%20set%20KEY%20zq81%26tw4x&b=1").get("zq81&tw4x"))
        for text in ("see https://example.com/a%20b+c", "1 + 1 = 2", "vault%20set%20KEY and open the page"):
            self.assertEqual(self.found(text), {}, text)

    def test_a_name_is_never_looked_for(self):
        for start in (["vault set KEY", "> The value?"], ["vault set", "> Which name?"], ["vault set KEY zqhunter2", "> Stored."]):
            for text in ("the name is PROD_KEY", "please call it PROD_KEY then"):
                self.assertNotIn("PROD_KEY", self.found(*start, text), (start, text))

    def test_one_very_long_word_takes_no_time(self):
        said = "vault set KEY zq81tw4x\n" + "a" * 60_000
        began = time.monotonic()
        found = vault_turns._Removed()
        found.command(said)
        self.assertLess(time.monotonic() - began, 5)

    def test_a_sign_said_as_a_word_counts_as_none(self):
        self.assertEqual(self.found("vault set KEY", "z q 8 1 minus capital T 4 x"), {"z q 8 1 minus capital T 4 x": True})

    def test_a_short_answer_with_numbers_is_not_looked_for(self):
        for text in ("one and two", "two of the six", "at five to six"):
            self.assertEqual(self.found("vault set KEY", text), {}, text)
        self.assertIn("zq eight one dash Tw4x", self.found("vault set KEY", "zq eight one dash Tw4x"))

    def test_a_command_is_read_whoever_wrote_it(self):
        self.assertEqual(self.found("volt set KEY zq81tw4x", "> I run vault set KEY zq81tw4x"), {"zq81tw4x": True})
        self.assertEqual(vault_turns.clean_text("run vault set KEY zq81tw4x")["removed"], [("zq81tw4x", True)])
        self.assertEqual(vault_turns.clean_text(DENTIST), {"text": DENTIST, "removed": []})
        done = subprocess.run([sys.executable, str(REPO / "src" / "vault_turns.py"), "text"], input=b"Please run vault set KEY zq81tw4x", capture_output=True)
        self.assertEqual(json.loads(done.stdout), {"text": vault_turns.clean_vault("Please run vault set KEY zq81tw4x"), "removed": [["zq81tw4x", True]]})

    def test_a_turn_changed_without_a_typed_command_stops_nothing(self):
        def left_out(text):
            return text.replace("zq%20one", "[left out]")
        with mock.patch.object(vault_turns, "clean_vault", left_out), mock.patch.object(vault_turns.grammar, "names_the_command", lambda t: "zq%20one" in t):
            texts, withheld, _more, _watch, found = vault_turns._clean_and_collect(turns(["see zq%20one", "> ok", DENTIST]))
        self.assertEqual((texts, withheld, found), (["see [left out]", "ok", DENTIST], [False] * 3, []))

    def test_the_name_and_talk_about_the_command_are_not_looked_for(self):
        for said in (["vault set", "TEST_KEY"], ["vault set", "the wifi password"], ["vault set my AWS secret key"], ["what is the vault set command"], ["> I stored zq81tw4x"], ["book the dentist"]):
            self.assertEqual(self.found(*said), {}, said)


if __name__ == "__main__":
    unittest.main(verbosity=2)
