"""
One voice turn on an Echo, start to end: the wake or button that began it,
HA's pipeline run (em_esphome), the reply and its playback, barge-ins over
it, and follow-ups HA continues. Also where a turn's mic frames are queued.

Moved out of em_controller (2026-11) with no change to the bodies.
"""

import asyncio
import contextlib
import logging
import time

import em_alarm
import em_barge_watcher
import em_house_announce
import em_muselink
import em_device
import em_esphome as esphome
import em_leds
import em_listen
import em_playback
import em_player
import em_scenes
import em_state
import em_wire
import em_wakeword

log = logging.getLogger("echomuse")


# How long a follow-up listening window (opened after every answer that
# actually said something — see the turn loop in _run_voice_locked) waits
# for the user to start a next sentence before giving up quietly and
# returning to wake-word idle. User-tuned: long enough for a real
# back-and-forth reply, short enough that the mic doesn't sit hot picking up
# unrelated room chatter for too long.
# The follow-up window, and the ring that counts it down, are the same number
# on purpose: a ring describing a window longer than the one that exists stops
# part-way round and reads as the Echo giving up early.
#
# 5.0 rather than 9.0 because 5 is what the turn actually gets. A silent
# follow-up never reaches the branch this value bounds — the speech gate holds
# audio back until Silero hears something, so `listening_since` stays None and
# em_turnclock closes the turn on FIRST_AUDIO_GRACE instead. Asking for 9 made
# the ring 12 segments over 9s while the window was 5, so it reached segment 6
# and the outcome cue painted over it, every time, since 2026-08-17.
FOLLOWUP_NO_SPEECH_TIMEOUT = 5.0

# Bound on waiting for a barge's claim (hold 250ms, wakeArbitrationMs up to
# a few hundred); past it the turn loop acts on the barge as it stands.
BARGE_DECISION_TIMEOUT_S = 3.0


def put_voice_frame(device: em_device.Device, chunk: bytes) -> None:
    """Queue session audio for the turn, dropping the OLDEST when full — the
    same rule as the stream path, for the same reason: STT wants the tail
    contiguous with real time."""
    q = device.voice_queue
    try:
        q.put_nowait(chunk)
    except asyncio.QueueFull:
        try:
            q.get_nowait()
            q.put_nowait(chunk)
        except (asyncio.QueueEmpty, asyncio.QueueFull):
            pass


async def _run_muse_call(device: em_device.Device) -> str:
    """Hold a speech-to-speech call with Muse on this device, and say why it ended.

    Entered from the voice turn, once the transcript asked for Muse and Home
    Assistant's run has been aborted. The turn still holds `voice_lock` and
    `oww_paused`, so the wake word stays suppressed and nothing else can take
    the speaker for the length of the call.

    The device ends its microphone stream at every end of speech; `rearm_microphone`
    opens the next one, so the conversation outlives any single stream.
    """
    audio = em_muselink.EchoCallAudio(device.voice_queue)

    # The ring says the call is on, for as long as it is on. A voice turn's
    # ring is armed by the caller wrapping its PCM source; this path streams
    # straight to the speaker, so without this the thinking spinner from the
    # handover just sits there until its own 135s dead-man clears it, and
    # there is no way to tell a live call from a finished one.
    #
    # The meter throbs with Muse's voice, so it reads as "Muse is talking";
    # between answers it rests at the listening colour, which reads as "your
    # turn". Both carry a dead-man TTL refreshed from here, because a call
    # outlives any fixed one and a controller that dies mid-call must still
    # let the device clear its own ring.
    # Purple, and only ever purple, so a call is unmistakable: no other ring
    # in the system uses it, and "is Muse still on?" should not need working
    # out from a colour that also means listening to Home Assistant.
    purple = [160, 0, 255]
    speaking = dict(device.led_scene["meter_anim"])
    speaking["colors"] = [purple]
    speaking["ttlSec"] = em_scenes.meter_ttl(0.0)
    waiting = dict(device.led_scene["listening_anim"])
    waiting["colors"] = [purple] * em_scenes.NUM_LEDS
    waiting["ttlSec"] = speaking["ttlSec"]

    async def _ring() -> None:
        # Starts at 0, not -1. At -1 the first pass read "Muse is talking"
        # and sent the meter, which renders nothing while nothing is playing:
        # the ring stayed dark until Muse's first word, so there was no sign
        # the call was live and nothing told the listener to start talking.
        # They waited for the light; the light waited for them (2026-11-17).
        seen = 0
        # Solid purple immediately, before anything else can take a turn.
        await device.send_led_anim(waiting)
        while True:
            # More audio queued since the last look means Muse is talking.
            talking = audio.played_frames != seen
            seen = audio.played_frames
            # Sent every pass, not only on a change: the same message is both
            # the state and the dead-man refresh.
            await device.send_led_anim(speaking if talking else waiting)
            await asyncio.sleep(max(1.0, speaking["ttlSec"] / 3))

    async def _watch() -> None:
        """Where the microphone audio is going, while a call says it gets none."""
        while True:
            log.info(
                "[%s] call state: oww_paused=%s voice_q=%d mic_q=%d "
                "mic_gated=%s speaking=%s mic_frames=%d",
                device.device_id, device.oww_paused.is_set(),
                device.voice_queue.qsize(), device.mic_queue.qsize(),
                getattr(device, "mic_gated", "?"),
                getattr(device, "speaking", "?"), audio.mic_frames)
            await asyncio.sleep(3)

    playback = asyncio.create_task(
        em_playback.run_streaming_post_turn_playback(device, audio.playback()))
    rearm = asyncio.create_task(
        em_muselink.rearm_microphone(audio, device.mic_start_turn))
    ring = asyncio.create_task(_ring())
    watch = asyncio.create_task(_watch())
    try:
        return await em_muselink.place_call(audio)
    except Exception as exc:
        log.error(f"[{device.device_id}] Muse call failed: {exc}")
        return f"failed: {exc}"
    finally:
        # Closing ends audio.playback(), which lets the speaker stream finish
        # and send the device its EOS. Without that the device's barge flush
        # would stay armed and swallow the next turn's audio.
        audio.close()
        rearm.cancel()
        ring.cancel()
        watch.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(playback), 10)
        except (asyncio.TimeoutError, Exception):
            playback.cancel()
        await asyncio.gather(rearm, playback, ring, watch, return_exceptions=True)
        # Hand the ring back: the turn's own end cue paints over this.
        await device.send_led_anim(dict(device.led_scene["done_anim"]))

def _drain_voice(device: em_device.Device) -> int:
    n = 0
    while True:
        try:
            device.voice_queue.get_nowait()
            n += 1
        except asyncio.QueueEmpty:
            return n


async def _record_announcement(device: em_device.Device) -> bytes:
    """Pull mic frames until the person stops talking, or the wait expires."""
    buf = bytearray()
    speech = False
    last_speech = 0.0
    started = time.monotonic()
    while True:
        now = time.monotonic()
        if now - started > em_house_announce.MAX_S:
            break
        if not speech and now - started > em_house_announce.WAIT_S:
            break
        if speech and now - last_speech > em_house_announce.HUSH_S:
            break
        try:
            item = await asyncio.wait_for(device.voice_queue.get(), timeout=0.3)
        except asyncio.TimeoutError:
            continue
        if item is None or isinstance(item, str):
            if speech:
                break
            continue
        pcm = bytes(item)
        buf.extend(pcm)
        if em_house_announce.is_speech(pcm):
            speech = True
            last_speech = time.monotonic()
    return bytes(buf) if speech else b""


async def _play_announcement(pcm: bytes) -> None:
    async def one(d: em_device.Device) -> None:
        try:
            await d.stream_speaker(pcm)
        except Exception:
            log.exception(f"[{d.device_id}] house announce playback failed")

    tasks = []
    for d in list(em_state.devices.values()):
        if d.data_ws is None:
            continue
        tasks.append(asyncio.create_task(one(d)))
    if tasks:
        await asyncio.gather(*tasks)
    seconds = len(pcm) / (em_wire.SPEAKER_RATE * 2) + em_wire.SPEAKER_PRIME_SECONDS
    await asyncio.sleep(seconds)


async def _broadcast_recorded(device: em_device.Device, recorded: bytes) -> None:
    """Play a recording that was already spoken, on every connected device."""
    if not recorded or not em_house_announce.is_speech(recorded):
        log.info(f"[{device.device_id}] Announcement empty — not sending")
        return
    playback = em_house_announce.chime() + em_house_announce.to_speaker(recorded)
    log.info(
        f"[{device.device_id}] Announcing {len(recorded)} bytes to the house"
    )
    await _play_announcement(playback)


async def _house_announce(device: em_device.Device) -> None:
    """Ask on this device, record the answer, play it on every device."""
    prompt = em_house_announce.load_prompt()
    if not prompt:
        log.error("[announce] prompt missing — not asking")
        return
    log.info(f"[{device.device_id}] Asking what to announce")
    if device.private_listening:
        await device.mic_start_turn()
    else:
        await device.mic_start()
    _drain_voice(device)
    device.listening = True
    await em_leds.leds_listening(device)
    await device.stream_speaker(prompt)
    await asyncio.sleep(len(prompt) / (em_wire.SPEAKER_RATE * 2) + 0.4)
    _drain_voice(device)
    recorded = await _record_announcement(device)
    await device.mic_stop()
    device.listening = False
    await em_leds.leds_off(device)
    if not recorded:
        log.info(f"[{device.device_id}] Announcement empty — not sending")
        return
    playback = em_house_announce.chime() + em_house_announce.to_speaker(recorded)
    log.info(
        f"[{device.device_id}] Announcing {len(recorded)} bytes to the house"
    )
    await _play_announcement(playback)

async def run_voice_locked(device: em_device.Device, trigger_label: str = "unknown",
                            is_wakeword: bool = False, session: int | None = None):
    """
    session: the private-listening session this turn listens on
    (docs/listening.md), or None for a turn fed by the stream or by a bounded
    turn stream. Its held audio is delivered AFTER the stale-frame drain below,
    and it is closed at end of speech.

    is_wakeword: explicit flag for whether this turn was triggered by wake-
    word detection (as opposed to a button press). Used to decide preroll
    discard (see C3) — kept as its own parameter rather than inferred by
    parsing trigger_label (which is a free-form string meant for logging/
    trace display, not a control-flow key) so a future change to the label
    format can't silently change behaviour here.
    """
    drained = 0
    while not device.mic_queue.empty():
        try:
            device.mic_queue.get_nowait()
            drained += 1
        except asyncio.QueueEmpty:
            break
    while not device.voice_queue.empty():
        try:
            device.voice_queue.get_nowait()
            drained += 1
        except asyncio.QueueEmpty:
            break
    if drained:
        log.info(f"[{device.device_id}] Voice turn: drained {drained} stale frames")
    if session is not None:
        # After the drain, never before it: the drain is for stale audio, and
        # this is the command. The router held whatever arrived ahead of the
        # wake; from here its live frames land in voice_queue directly.
        device.listen_session = session
        held = device.listen_router.open(session, asyncio.get_event_loop().time())
        for chunk in held:
            put_voice_frame(device, chunk)
        log.info(f"[{device.device_id}] session {session}: {len(held)} frames "
                 f"({len(held) * 80}ms) held ahead of the wake")
    # Voice preempts music: pause an active media session for the whole
    # conversation (incl. continuations) and resume it afterwards. The
    # matching resume_interrupted below only fires if this interrupt
    # actually paused something.
    await em_player.interrupt(device.device_id)
    try:
        async with device.voice_lock:
            if is_wakeword and em_alarm.ringing_devices():
                await em_alarm.dismiss_by_speech(device)
                return
            log.info(f"[{device.device_id}] Voice turn starting (esphome mode)")
            device.listening = True
            await em_leds.leds_listening(device)
            await em_device.push_device_state(device)

            stop_spin = asyncio.Event()
            spin_task = None
            # Follow-up countdown — runs only during a follow-up window.
            countdown_task = None
            # Barge-in watcher state — reset per turn iteration below.
            watcher          = None
            playback_started = asyncio.Event()

            async def stop_watcher():
                nonlocal watcher
                if watcher is None:
                    return
                watcher.cancel()
                try:
                    await watcher
                except asyncio.CancelledError:
                    pass
                except Exception as e:
                    log.warning(f"[{device.device_id}] Barge watcher error: {e}")
                watcher = None

            async def cleanup_esphome():
                nonlocal countdown_task
                device.thinking  = False
                device.listening = False
                await em_device.push_device_state(device)
                stop_spin.set()
                # Cancel the countdown too, or a pending tick paints a partial
                # ring after leds_turn_end has cleared it — the ring would go
                # dark and then show three segments for half a second.
                if countdown_task is not None and not countdown_task.done():
                    countdown_task.cancel()
                    try:
                        await countdown_task
                    except asyncio.CancelledError:
                        pass
                countdown_task = None
                if spin_task and not spin_task.done():
                    spin_task.cancel()
                    try:
                        await spin_task
                    except asyncio.CancelledError:
                        pass
                await em_leds.leds_turn_end(device)

            async def on_thinking_esphome():
                nonlocal spin_task, watcher, countdown_task
                if stop_spin.is_set():
                    return  # cleanup already ran; turn is over
                # The user spoke, so the window did not run out: stop the
                # countdown before the spinner takes the ring, or its next
                # frame lands on top of the spinner.
                if countdown_task is not None and not countdown_task.done():
                    countdown_task.cancel()
                    countdown_task = None
                device.thinking  = True
                device.listening = False
                await em_device.push_device_state(device)
                log.info(f"[{device.device_id}] Thinking (esphome)")
                if not device.cancel_event.is_set() and (
                    spin_task is None or spin_task.done()
                ):
                    spin_task = asyncio.create_task(
                        em_leds.leds_spin_green(device, stop_spin)
                    )
                if device.private_listening:
                    # End of speech: close the session (and its beam lock,
                    # or barges are heard on the turn's edge mic) or end a
                    # button/follow-up stream; back to local listening,
                    # which hears a barge-in itself (_private_barge).
                    if device.listen_session is not None:
                        await device.listen_close(reason="end_of_speech")
                        await device.beam_unlock()
                    else:
                        await device.mic_stop()
                    return
                # Barge-in watcher starts here, not at playback: STT has
                # ended (VAD_END), so anything on the mic from now on is
                # a potential interruption. Spans thinking → playback;
                # cancelled in the turn loop's finally.
                if device.barge_in_enabled and (
                    watcher is None or watcher.done()
                ):
                    watcher = asyncio.create_task(
                        em_barge_watcher.barge_watcher(device, playback_started)
                    )

            async def post_turn_play_esphome(pcm_chunks):
                nonlocal spin_task, watcher
                if spin_task is None or spin_task.done():
                    spin_task = asyncio.create_task(
                        em_leds.leds_spin_green(device, stop_spin)
                    )
                meter_refresh_task = None
                meter_on = None
                if device.led_anim_capable:
                    # Playback ring: throb with the response's live audio
                    # level (device-side "meter" pattern, RMS measured at
                    # the ALSA write). Replaces the thinking spinner on
                    # the device; spin_task keeps waiting on stop_event
                    # and its finally still clears the ring at turn end.
                    #
                    # RAISED WHEN AUDIO STARTS, NOT WHEN PLAYBACK IS SET UP.
                    # The meter renders the live speaker RMS, so before the
                    # device's ALSA write begins it draws an unlit ring. On
                    # the buffered path that was invisible (the fetch had
                    # already completed, so frames flushed at socket speed),
                    # but streaming moves the fetch+decode INSIDE playback:
                    # sending it here left the ring dark from the end of the
                    # spinner until HA returned audio — seconds on a slow
                    # response, and indistinguishable from a failed turn
                    # (user report 2026-07-31). The spinner keeps running
                    # until _meter_on fires, so the handover is continuous.
                    #
                    # A streamed response has no known duration up front.
                    # Refresh the same bounded dead-man TTL while PCM arrives:
                    # long speech cannot outlive its meter, but a controller
                    # crash still lets the device clear the ring on its own.
                    meter = dict(device.led_scene["meter_anim"])
                    meter["ttlSec"] = em_scenes.meter_ttl(0.0)

                    async def _refresh_meter_dead_man() -> None:
                        refresh_seconds = max(1.0, meter["ttlSec"] / 2)
                        while True:
                            await asyncio.sleep(refresh_seconds)
                            await device.send_led_anim(meter)

                    async def _meter_on() -> None:
                        nonlocal meter_refresh_task
                        if meter_refresh_task is not None:
                            return
                        await device.send_led_anim(meter)
                        meter_refresh_task = asyncio.create_task(
                            _refresh_meter_dead_man()
                        )

                    # The wrapper is applied by the playback itself, after it
                    # has registered this playback's start waiter (#203).
                    meter_on = _meter_on

                if device.private_listening:
                    # Defensive, for a turn that reached TTS without an end
                    # of speech: close as end of speech would have.
                    if device.listen_session is not None:
                        await device.listen_close(reason="playback")
                        await device.beam_unlock()
                elif device.barge_in_enabled:
                    # Barge-in (§3.2): keep the mic running through
                    # playback — the device's AEC subtracts the speaker
                    # output, which is what makes this safe (enable AEC
                    # before enabling barge-in; without it the watcher
                    # scores raw echo and the raised threshold is the
                    # only defence). The pre-AEC problems the mic_stop
                    # guarded against are gone: AGC no longer exists on
                    # the wake stream (v2.7.0) and echo content is
                    # cancelled at the source (v2.7.3).
                    #
                    # The watcher normally exists already (started at
                    # thinking onset); the phase flag switches it to the
                    # playback threshold. Defensive create for turns
                    # that reach TTS without an STT_VAD_END.
                    playback_started.set()
                    if watcher is None or watcher.done():
                        watcher = asyncio.create_task(
                            em_barge_watcher.barge_watcher(device, playback_started)
                        )
                else:
                    # Acoustic-feedback guard (barge-in off): stop the mic
                    # BEFORE playback, not just in the post-turn finally.
                    # With the mic running through TTS pre-AEC, the device
                    # processed its own speaker echo (63-65 junk frames per
                    # turn measured 2026-07-06) and sent it upstream on the
                    # same Wi-Fi radio receiving the TTS frames (speaker
                    # underruns → audible stutter). The finally's mic_stop
                    # stays as a safety net (StopMic no-ops when already
                    # stopped); restart is owned by the continuation branch /
                    # wake listener / button handler as before.
                    await device.mic_stop()

                try:
                    return await em_playback.run_streaming_post_turn_playback(
                        device, pcm_chunks, on_start=meter_on
                    )
                finally:
                    if meter_refresh_task is not None:
                        meter_refresh_task.cancel()
                        await asyncio.gather(
                            meter_refresh_task, return_exceptions=True
                        )

            # P0-1: no mic_start_turn() here on the initial (wake/button)
            # entry — for a wake turn the stream is already running on
            # ch6 and oww_paused routes frames to voice_queue. The
            # acoustic-feedback guard is mic_stop in
            # post_turn_play_esphome, sent immediately before TTS
            # playback; the finally below is only the safety net.
            #
            # Continuation loop: if HA sets continue_conversation on
            # INTENT_END, re-trigger immediately after TTS+drain rather
            # than returning to OWW idle. The reference implementation
            # (linux-voice-assistant) uses a 0.5s settle delay after TTS
            # before opening the mic — that's already covered by
            # the streaming playback path's buffer drain sleep, so no
            # additional delay is needed here.
            #
            # C2 fix (2026-07-05 review): the `finally` below runs
            # device.mic_stop() on every iteration, including the one
            # that decides to continue — previously nothing ever put the
            # stream back before looping into the next trigger_voice_turn,
            # so a continuation turn streamed from a stopped mic and
            # silently timed out as no_speech every time. Fixed by
            # calling device.mic_start() (no lock_mic — same ch6 stream
            # as the wake path; no-ops if somehow already running) in the
            # continuation branch, before looping.
            #
            # C3 fix: preroll_discard is 0 for button/continuation turns
            # (no wake-word tail to remove — discarding real audio here
            # just clips the first word/words, the exact bug P0-1 fixed
            # on the wake path) and VOICE_PREROLL_DISCARD only for the
            # initial wakeword-triggered turn.
            turn_label      = trigger_label
            preroll_discard = em_listen.tail_discard(
                is_wakeword, session is not None, esphome.VOICE_PREROLL_DISCARD)
            # None on the first (wake/button) turn — mints a fresh id there.
            # Carried forward across continuation/follow-up turns below so
            # HA's conversation agent keeps short-term context.
            conversation_id = None
            while True:
                should_continue = False
                turn_ok         = False
                try:
                    should_continue, turn_ok, conversation_id = await esphome.trigger_voice_turn(
                        device=device,
                        on_thinking=on_thinking_esphome,
                        post_turn_play=post_turn_play_esphome,
                        muse_call=_run_muse_call,
                        trigger_label=turn_label,
                        preroll_discard=preroll_discard,
                        conversation_id=conversation_id,
                        # Only follow-up turns get the longer, user-tuned
                        # grace period — the original wake/button/barge/
                        # HA-continuation turns keep em_turnclock's default.
                        no_speech_timeout=(
                            FOLLOWUP_NO_SPEECH_TIMEOUT if turn_label == "followup" else None
                        ),
                    )
                finally:
                    # Watcher spans thinking→playback and is owned here:
                    # every exit path (normal, barge, error, cancel)
                    # must stop it before the next iteration re-arms.
                    await _await_barge_decision(device)
                    await stop_watcher()
                    # On barge the mic stays up: the user's follow-up
                    # command is already flowing into voice_queue and a
                    # mic_stop/start cycle here would drop the words
                    # spoken in the same breath as the wake word.
                    if not device.barge_detected:
                        await device.mic_stop()
                    await cleanup_esphome()
                    log.info(f"[{device.device_id}] Voice turn complete (esphome mode)")

                if device.house_announce:
                    device.house_announce = False
                    await _house_announce(device)
                    break

                if device.house_announce_clip:
                    device.house_announce_clip = False
                    clip = device.turn_pcm or b""
                    device.turn_pcm = None
                    await _broadcast_recorded(device, clip)
                    break

                if device.barge_detected and device.barge_ceded:
                    # Another Echo won the interrupting utterance, or there is
                    # no pipeline behind this one. Playback has already been
                    # cancelled and that stays cancelled — the user spoke over
                    # this device and it must stop talking regardless of who
                    # answers. What it must NOT do is run the turn as well.
                    #
                    # The no-HA half records and cues HERE, not where the barge
                    # fired (#417). By now the interrupted turn has persisted
                    # and left last_turn_outcome as "barged", and
                    # _leds_turn_end reads exactly that — so recording earlier
                    # wrote a row nobody could see and a cue for an outcome
                    # that no longer existed. The watcher only carries the
                    # reason across.
                    no_ha = device.barge_no_ha
                    device.barge_detected = False
                    device.barge_ceded    = False
                    device.barge_no_ha    = None
                    device.cancel_event.clear()
                    device.last_wake = None
                    if no_ha:
                        # As the button's stand-down does a few hundred lines
                        # down: the listening ring is already lit from turn
                        # start, so this is a hold rather than a repaint, and
                        # barge_detected must be clear for the cue to survive
                        # _leds_turn_end's own guard.
                        await em_leds.leds_listening(device)
                        await esphome.record_dropped_wake(device, *no_ha)
                        await em_leds.leds_turn_end(device)
                    break

                if device.barge_detected:
                    # Barge-in: the watcher cancelled playback because
                    # the wake word was spoken over it. Re-enter a fresh
                    # turn immediately — same shape as continuation, but
                    # with the wake-word preroll discard (there IS a
                    # "…rhasspy" tail to drop this time).
                    device.barge_detected = False
                    device.cancel_event.clear()
                    log.info(f"[{device.device_id}] Barge-in: starting interrupting turn")
                    # Fresh conversation — an interrupting command is a new
                    # utterance, not a reply to what was just cut off.
                    conversation_id = None
                    await device.mic_start()  # defensive no-op if running
                    # Re-arm listening state — cleanup_esphome() in the
                    # finally just turned the ring off, which left the
                    # device dark while it was actually listening for the
                    # interrupting command (looked dead — user report
                    # 2026-07-08). Same re-arm as the continuation branch;
                    # no voice_queue drain here though, the follow-up
                    # words spoken after "hey rhasspy" are already in it.
                    device.listening = True
                    await em_leds.leds_listening(device)
                    await em_device.push_device_state(device)
                    turn_label      = "barge-in"
                    # A barge-in the Echo heard itself opened a session
                    # (_private_barge), which starts after the wake word.
                    preroll_discard = em_listen.tail_discard(
                        True, device.listen_session is not None,
                        esphome.VOICE_PREROLL_DISCARD)
                    # Reset spinner state for the next turn's thinking animation.
                    stop_spin.clear()
                    spin_task = None
                    # Fresh phase flag for the next turn's watcher.
                    playback_started = asyncio.Event()
                    continue

                if should_continue and not device.cancel_event.is_set():
                    log.info(f"[{device.device_id}] Continuing conversation (HA requested)")
                    # C2 fix: put the mic stream back before looping —
                    # the finally above just stopped it, and the next
                    # trigger_voice_turn will read from voice_queue,
                    # which is fed only while the device stream is
                    # running. No lock_mic — same ch6 stream as wake.
                    #
                    # A private Echo has no wake stream to reuse: the answer
                    # to a follow-up rides a bounded turn stream, exactly as
                    # a button press does — the user is expected to speak,
                    # and it ends at their end of speech.
                    if em_wakeword.follow_up_needs_turn_stream(
                            private=device.private_listening,
                            enabled=device.wake_word_enabled):
                        await device.mic_stop()
                        await device.mic_start_turn()
                    else:
                        await device.mic_start()
                    # Wake sound (#1095): the mic is open for an answer, with no wake word said.
                    if getattr(device, "wake_sound", False) and device.wake_cue_capable:
                        await device.play_cue("wake")
                    # Fresh stream starts with the VAD gate closed — the
                    # user must speak again from zero, same onset cost
                    # as any post-mic_stop restart. Acceptable for v1 of
                    # continuation (see review C2 wrinkle note); §3.4's
                    # device preroll ring will fix this properly later.
                    # Drain stale frames accumulated during TTS playback
                    # before the next turn begins — same as post-wake drain.
                    drained = 0
                    while not device.voice_queue.empty():
                        try:
                            device.voice_queue.get_nowait()
                            drained += 1
                        except asyncio.QueueEmpty:
                            break
                    if drained:
                        log.debug(f"[{device.device_id}] Continuation: drained {drained} stale frames")
                    # Re-arm listening state for the follow-up turn.
                    device.listening = True
                    await em_leds.leds_listening(device)
                    await em_device.push_device_state(device)
                    turn_label      = "continuation"
                    preroll_discard = 0
                    # Reset spinner state for the next turn's thinking animation.
                    stop_spin.clear()
                    spin_task = None
                    # Fresh phase flag for the next turn's watcher.
                    playback_started = asyncio.Event()
                elif turn_ok and not device.cancel_event.is_set():
                    # Open a follow-up window ONLY after a turn that actually
                    # produced a spoken answer (trace.outcome == "ok" — see
                    # trigger_voice_turn) and HA didn't itself ask a follow-up
                    # question. This is deliberately narrower than "wasn't a
                    # clean no-speech timeout": PR #208 review caught that
                    # every failure outcome (stream_timeout, pipeline_refused,
                    # tts_error, no_tts) also left the old no_speech_timeout_hit
                    # check False, so a turn that errored out — or one that
                    # only picked up noise without producing a real reply —
                    # opened a window exactly like a real answer did. Noise
                    # alone must close the loop, not extend it.
                    #
                    # No chime — a follow-up turn that starts silently and a
                    # chime playing into a mic that's about to listen for it
                    # were the two ways this used to loop forever (device
                    # hears its own tone, speech_seen latches true, the
                    # no-speech timeout can never fire again for that turn).
                    #
                    # Chains: another "ok" answer re-enters this branch and
                    # opens another window. Ends the moment a "followup" turn
                    # comes back with turn_ok=False (see the final `else`) —
                    # noise, silence, or a genuine error all close it the same
                    # way, just distinguished from an initial accidental wake
                    # by the longer FOLLOWUP_NO_SPEECH_TIMEOUT grace period.
                    log.info(f"[{device.device_id}] Opening follow-up listening window ({FOLLOWUP_NO_SPEECH_TIMEOUT}s)")
                    # Same split as the continuation branch above, and for the
                    # same reason: a private Echo sends NOTHING on the wake
                    # stream, so reopening it here listens to silence for nine
                    # seconds and the window can only ever end in a timeout.
                    # The follow-up rides a bounded turn stream instead, as a
                    # button press does.
                    if device.private_listening:
                        await device.mic_stop()
                        await device.mic_start_turn()
                    else:
                        await device.mic_start()
                    drained = 0
                    while not device.voice_queue.empty():
                        try:
                            device.voice_queue.get_nowait()
                            drained += 1
                        except asyncio.QueueEmpty:
                            break
                    if drained:
                        log.debug(f"[{device.device_id}] Follow-up window: drained {drained} stale frames")
                    device.listening = True
                    await em_leds.leds_listening(device)
                    await em_device.push_device_state(device)
                    # Then count the window down on the ring. Started after the
                    # listening frame so the ring is full for the first tick.
                    countdown_task = asyncio.create_task(
                        em_leds.leds_followup_countdown(device, FOLLOWUP_NO_SPEECH_TIMEOUT)
                    )
                    turn_label      = "followup"
                    preroll_discard = 0
                    stop_spin.clear()
                    spin_task = None
                    playback_started = asyncio.Event()
                else:
                    break

    finally:
        # Drain voice_queue BEFORE clearing oww_paused. If we clear first,
        # handle_data immediately starts routing new frames to mic_queue —
        # correct. But voice_queue still contains frames that arrived during
        # the turn (post-TTS playback, during the buffer drain sleep). Those
        # frames will sit in voice_queue until the NEXT wake detection flips
        # oww_paused back, at which point they arrive at _stream_mic_audio as
        # preamble before the user has said anything — Whisper then transcribes
        # 10+ seconds of ambient noise mixed with the actual utterance.
        # Draining here, while oww_paused is still set, ensures voice_queue is
        # empty before routing flips. The post-turn drain in wake_word_listener
        # (after _run_voice_locked returns) becomes a belt-and-braces no-op.
        _drained = 0
        while not device.voice_queue.empty():
            try:
                device.voice_queue.get_nowait()
                _drained += 1
            except asyncio.QueueEmpty:
                break
        if _drained:
            log.info(
                f"[{device.device_id}] oww_paused drain: "
                f"{_drained} stale frames cleared before routing flip"
            )
        if device.listen_session is not None:
            # Every exit path, including a cancel mid-command: the Echo must
            # not keep sending for a turn that is over.
            with contextlib.suppress(Exception):
                await device.listen_close(reason="turn_end")
        device.oww_paused.clear()
        device.oww_paused_since = None
        log.info(f"[{device.device_id}] oww_paused cleared")
        # Release the arbitration claim so another device answering a
        # genuinely new utterance isn't suppressed by a stale window.
        em_state.wake_arbiter.release(device.device_id)
        # Conversation over — un-pause a media session this turn preempted.
        await em_player.resume_interrupted(device.device_id)


async def _await_barge_decision(device: em_device.Device) -> None:
    """Wait for a barge's claim to resolve before the turn loop acts on it.

    A barge sets barge_detected, flushes, then holds its claim. A reply the
    flush ends inside the hold ends the turn early, and the loop started the
    interrupting turn before the claim's cancel_event landed on it, or before
    barge_ceded said another Echo had won (VVV 2026-10-23: reply cut, barge
    turn gone in 199ms). Bounded so a lost decision cannot hang the loop.
    """
    if device.barge_detected and not device.barge_decided.is_set():
        try:
            await asyncio.wait_for(device.barge_decided.wait(), BARGE_DECISION_TIMEOUT_S)
        except asyncio.TimeoutError:
            log.warning(f"[{device.device_id}] barge decision not made in "
                        f"{BARGE_DECISION_TIMEOUT_S}s — acting on it as it stands")
