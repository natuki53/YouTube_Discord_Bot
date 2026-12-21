import unittest
from types import SimpleNamespace as Obj

from bot.music.control import ControlError
from bot.music.mcp_member import member_call


def bot_for(guilds, ready=True):
    return Obj(is_ready=lambda: ready, get_guild=guilds.get)


def guild(voice_map, unavailable=False):
    return Obj(unavailable=unavailable, voice_channels=[
        Obj(id=channel, voice_states=dict.fromkeys(users))
        for channel, users in voice_map.items()
    ])


class MemberCallTests(unittest.TestCase):
    def test_each_identity_uses_its_own_voice(self):
        bot = bot_for({1: guild({11: [42], 12: [43]}), 2: guild({21: [44]})})
        self.assertEqual(member_call(bot, {1: 10, 2: 20}, "42"), (42, 1, 10, 11))
        self.assertEqual(member_call(bot, {1: 10, 2: 20}, "43"), (43, 1, 10, 12))
        self.assertEqual(member_call(bot, {1: 10, 2: 20}, "44"), (44, 2, 20, 21))

    def test_unlisted_no_voice_and_unknown_identity(self):
        bot = bot_for({1: guild({11: [42]}), 2: guild({21: [43]})})
        for identity in ("", None, "44", "43", "４２"):
            with self.subTest(identity=identity):
                with self.assertRaises(ControlError):
                    member_call(bot, {1: 10}, identity)

    def test_refuses_ambiguous_destination(self):
        bot = bot_for({1: guild({11: [42]}), 2: guild({21: [42]})})
        with self.assertRaises(ControlError):
            member_call(bot, {1: 10, 2: 20}, "42")
