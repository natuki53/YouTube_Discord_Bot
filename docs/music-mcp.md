# Music Room MCP

Music MCP is disabled by default. It exposes only music_play and music_status;
the existing Web UI and Discord slash commands are independent.

Every caller signs in to Discord via FastMCP's Discord OAuth provider, using
only the identify scope. The proxy runs OAuth with PKCE and user consent, and
accepts the ChatGPT callback URLs and the Codex loopback callback
`http://127.0.0.1:<port>/callback`. Membership and voice state are checked by
the bot for each use. No email, Discord guild list scope, or account allowlist
is required. Targets are limited to configured Discord guilds plus a notification
channel per guild. If the caller has no eligible active call or more than one,
nothing changes. Playback rechecks the selected voice channel around the search,
and the existing MusicControl will not move a bot from another active channel.
`music_status` returns the current track and the waiting track titles in playback
order for the caller's current call.

## Deployment

- Register /auth/callback on the dedicated HTTPS hostname in Discord OAuth2.
  Keep existing redirect URIs and the existing secret unchanged.
- Route only that hostname through the Music Room tunnel to
  http://youtube-bot:8091 on the private Docker network. Do not publish port
  8091 on the host. Existing web routes continue listening on :8080.
- Set MUSIC_MCP_HOSTNAME, MUSIC_MCP_GUILDS_JSON (guild ID to bot text-channel
  ID), MUSIC_MCP_SIGNING_KEY, and MUSIC_MCP_STORAGE_KEY via the protected runtime
  environment. Use an independently generated signing key and Fernet key.
  Reuse the already-configured DISCORD_CLIENT_ID and DISCORD_CLIENT_SECRET
  from the secure bot runtime. Never put keys in Git.
- Set MUSIC_MCP_ENABLED=1 only for the intended deployment. The proxy stores
  its encrypted state under the bot's data volume; retain it across rollouts.
- Check the public OAuth metadata and unauthorized MCP response first. Then
  connect the private ChatGPT plugin from a real Discord account and use
  music_status before attempting any playback. To revoke a guild, remove it
  from the mapping and roll out the updated runtime configuration.

## Codex sign-in

Run `codex mcp login music-room` and complete Discord authorization in your
browser. If the CLI cannot find the server bundled with the installed plugin,
pass the same server URL for the login command. Replace the example host with
the deployed MCP hostname.

```sh
codex mcp -c 'mcp_servers.music-room.url="https://music.example.com/mcp"' login music-room
```
