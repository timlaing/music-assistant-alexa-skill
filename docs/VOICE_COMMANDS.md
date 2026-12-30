# Voice Commands

Every locale’s voice model uses the invocation name **music assistant** — the same name Music Assistant addresses when it starts or pauses playback on its own:

| Command                                                                    | Behavior                                                                  |
| -------------------------------------------------------------------------- | ------------------------------------------------------------------------- |
| Alexa, ask Music Assistant to play Teardrop                                | Find a song and start a similar-song mix                                  |
| Alexa, ask Music Assistant to play One by Metallica                        | Match the song title and artist                                           |
| Alexa, ask Music Assistant to play songs by Linkin Park                    | Queue the artist's tracks                                                 |
| Alexa, ask Music Assistant to play the album Hybrid Theory                 | Queue an album in order                                                   |
| Alexa, ask Music Assistant to play the album One More Light by Linkin Park | Match the album title and artist                                          |
| Alexa, ask Music Assistant to play my playlist Favorites                   | Play a library playlist                                                   |
| Alexa, ask Music Assistant to play the audiobook Papis Pony                | Find an audiobook or audio drama in the provider catalogue and play it    |
| Alexa, ask Music Assistant to play music                                   | Pick a random recommended song and start a mix from it                    |
| Alexa, ask Music Assistant to play similar songs                           | Replace the upcoming tracks with a mix based on the current song          |
| Alexa, ask Music Assistant to play Teardrop by Massive Attack next         | Play a song right after the current one; a running mix continues after it |
| Alexa, ask Music Assistant to add this song to my favorites                | Heart the current song in Music Assistant                                 |
| Alexa, ask Music Assistant to remove this song from my favorites           | Remove the heart from the current song                                    |
| Alexa, ask Music Assistant to add this song to my library                  | Save the current song to the Music Assistant library                      |
| Alexa, ask Music Assistant to remove this song from my library             | Remove the current song from the Music Assistant library                  |
| Alexa, ask Music Assistant to play my favorites                            | Play your favorite songs, shuffled                                        |
| Alexa, ask Music Assistant to resume music                                 | Continue this Echo's queue where it stopped, if it still has songs        |
| Alexa, ask Music Assistant to shuffle this album / playlist                | Shuffle the remaining tracks once, without turning on shuffle mode        |
| Alexa, ask Music Assistant what is playing / what is next                  | Announce the current or next song                                         |
| Alexa, ask Music Assistant what played before this                         | Announce the previous queue entry                                         |
| Alexa, ask Music Assistant to start radio                                  | Resume this Echo's current or last station, or pick a random saved one    |
| Alexa, ask Music Assistant to start BBC Radio 6 Music                      | Start a station saved in the Music Assistant radio library                |
| Alexa, ask Music Assistant to change to next / previous station            | Move through saved stations alphabetically, only while radio is playing   |

## German audiobook dialogue

The German (`de-DE`) model supports both a direct request and a two-turn dialogue. For example:

- `Alexa, sage Music Assistant, spiele das Hörspiel Bibi und Tina Folge 23.`
- `Alexa, sage Music Assistant, spiele das Hörspiel.` Alexa asks `Welches Hörspiel möchtest du hören?`; reply with a title or a series and episode number. The skill searches the mapped user's audiobook catalogue without requiring a previously saved playlist or favorite.

To make this easier to say, create an Alexa routine:

1. Set the voice trigger to `Hörspiel Kiste`.
2. Add a custom action with the text `Sage Music Assistant, spiele das Hörspiel` (without the wake word).
3. Select the Echo you speak to as the execution device, if available in your Alexa app. This allows one routine to use the requesting device's existing player and user mapping.

After updating the skill software, redeploy the existing personal skill using Setup → Review & deploy so Amazon builds the updated German interaction model. Keep the invocation name `music assistant` because Music Assistant's Alexa provider still uses it for playback. The routine is only a friendly voice trigger, not a second skill.

Audiobook voice requests select the beginning (schema 102 or newer) or the first chapter (older servers); use resume to continue the existing queue. Older servers need chapter metadata for chapter selection, so chapterless books may require a newer server for an explicit restart. The dialogue and routine have been verified on a real German Echo. Actual start latency can vary: the skill announces the selection, then Music Assistant provides a stream and Alexa starts playback. Use the Invocations page (`/invocations`) to distinguish search and playback delays. Per-device profile and history attribution must be verified with your own music provider.
