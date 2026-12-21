"""Use only the OAuth-confirmed member's current allowlisted Discord call."""
from .control import ControlError


def member_call(bot, guild_channels, identity):
    if not isinstance(identity, str) or not identity.isascii() or not identity.isdecimal() or len(identity) > 20:
        raise ControlError("Discordの本人確認が済んでいません。")
    actor = int(identity)
    if actor <= 0 or not bot.is_ready():
        raise ControlError("Discordへの接続を確認できません。")

    eligible = []
    for guild_id, text_channel in guild_channels.items():
        guild = bot.get_guild(guild_id)
        if guild is None or guild.unavailable:
            continue
        for voice in guild.voice_channels:
            if actor in voice.voice_states:
                eligible.append((actor, guild_id, text_channel, voice.id))
    if len(eligible) != 1:
        raise ControlError("許可済みサーバーの通話に一つだけ入ってから実行してください。")
    return eligible[0]
