"""App-level update orchestration extracted from KeyQuestApp."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import TYPE_CHECKING

import pygame

from modules import diagnostics, sentence_merge, update_manager
from modules.app_paths import get_app_dir
from modules.foreground import ComingForward, started_by_setup
from modules.version import __version__


if TYPE_CHECKING:
    from modules.keyquest_app import KeyQuestApp


UPDATE_PERIODIC_INTERVAL_S = 4 * 3600
# Long enough for a screen reader to begin on a window that has just arrived.
HELD_MESSAGE_DELAY_S = 1.0
# The menu line comes 1.8 seconds into a start and interrupts what is being said.
AFTER_MENU_LINE_S = 3.5
# Long enough to hear all of it before "Update available" can replace it.
QUIET_AFTER_FAILURE_S = 9.0


def bat_launcher_creationflags() -> int:
    """Creation flags for spawning the detached update ``.bat`` helper.

    Deliberately does NOT use ``DETACHED_PROCESS``. A detached process has no
    console at all, and Windows console filters such as ``find.exe`` (used by the
    launcher's ``tasklist | find " <pid> "`` wait-loop) hang forever when started
    without a console — Windows even auto-allocates a stray console window for the
    orphaned ``find``, which is the "stuck cmd window" users saw. ``CREATE_NO_WINDOW``
    gives the helper a real but invisible console (so ``find`` works) with no visible
    window, and ``CREATE_NEW_PROCESS_GROUP`` keeps it detached from the parent's
    Ctrl-C group so it still survives the app exiting.
    """
    return (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )


class AppUpdateController:
    """Own the background update workflow for the running app."""

    # (when to say it, what to say): see _say_held_message.
    _held_message: tuple[float, str] | None = None
    # When the window last arrived in front of another program.
    _arrived_at: float = 0.0
    _quiet_until: float = 0.0
    _coming_forward: ComingForward | None = None

    def __init__(self, app: "KeyQuestApp") -> None:
        self.app = app
        self._update_lock = threading.Lock()
        self._update_check_thread = None
        self._update_check_result = None
        self._update_download_thread = None
        self._update_download_result = None
        self._pending_update_release = None
        self._pending_update_manual = False
        self._update_status = "Ready to check for updates."
        self._update_downloaded_bytes = 0
        self._update_total_bytes = 0
        self._last_spoken_download_milestone = 0
        self._update_error_message = ""
        self._update_periodic_last_check: float = time.monotonic()
        self._self_update_supported = update_manager.can_self_update()
        self._portable_update_mode = (
            self._self_update_supported and update_manager.is_portable_layout(get_app_dir())
        )
        self._fallback_apply_result: dict | None = None
        self._rollback_backup_zip = None

    @property
    def self_update_supported(self) -> bool:
        return self._self_update_supported

    @property
    def portable_update_mode(self) -> bool:
        return self._portable_update_mode

    @property
    def update_status(self) -> str:
        return self._update_status

    @property
    def update_downloaded_bytes(self) -> int:
        return self._update_downloaded_bytes

    @property
    def update_total_bytes(self) -> int:
        return self._update_total_bytes

    def start_startup_update_check_if_enabled(self) -> None:
        """Start a background update check when installed and enabled."""
        # Runs regardless of self-update support: a portable copy updated by
        # hand still has sentence content to merge, and this is also what
        # establishes the baseline on installs predating the feature.
        self._merge_shipped_sentences()
        if self._self_update_supported:
            update_manager.cleanup_stale_update_files()
            self._verify_pending_update()
        if not self._self_update_supported:
            return
        if not self.app.state.settings.auto_update_check:
            return
        self.start_update_check(manual=False)

    def _merge_shipped_sentences(self) -> None:
        """Merge any sentence files delivered by an update into the user's folder.

        Says something only when there is news, and only once per update.  The
        "kept unchanged" part matters most: a user who customized a file needs to
        know their copy was preserved rather than silently superseded, and they
        cannot see the folder to check.
        """
        try:
            app_dir = get_app_dir()
            staged = (Path(app_dir) / sentence_merge.INCOMING_DIR_NAME).is_dir()
            result = sentence_merge.merge_sentences(app_dir)
        except Exception:
            self.app._record_update_event("Sentence merge failed; user content left untouched.")
            return

        # With no staged update the shipped defaults are the source, so an
        # edited file is "kept" on every launch. Reporting that is news only
        # when an update actually arrived; otherwise it was said at every start.
        if not staged:
            result.kept_customized = []

        # The merge now runs on every startup (the shipped defaults are always a
        # valid source), so only record it when it actually did something.
        # Otherwise this wrote two lines into the user's log on every launch,
        # forever, and buried the entries that matter.
        if not result.ran or not (result.added or result.updated or result.kept_customized):
            return

        self.app._record_update_event(
            f"Sentence merge: added={result.added}, updated={result.updated}, "
            f"kept customized={result.kept_customized}."
        )
        message = result.announcement()
        if message:
            # No priority window. The startup menu item is announced 1800 ms in
            # with the default interrupt=True, so a 3-second protected window
            # protected nothing and simply guaranteed this was cut off partway.
            # Queue it politely instead; it is information, not an alert.
            # NOTE (open): properly sequencing this AFTER the menu announcement
            # needs a deferral hook that does not exist yet, so a long summary
            # can still be clipped. See the sentence-merge entry in HANDOFF.
            self.app.speech.say(message, interrupt=False)

    def _verify_pending_update(self) -> None:
        """Check whether a previously staged update actually applied."""
        result = update_manager.check_pending_update_marker(
            get_app_dir(), __version__
        )
        if started_by_setup(sys.argv) or result:
            # The user may have moved to another program while it installed.
            self._come_forward()
        if result == "success":
            self.app._record_update_event(
                "Post-restart verification: update applied successfully."
            )
        elif result == "failed":
            self.app._record_update_event(
                f"Post-restart verification: update did NOT apply. "
                f"Still running version {__version__}."
            )
            self._held_message = (
                time.monotonic() + AFTER_MENU_LINE_S,
                "A recent update did not apply successfully. "
                "KeyQuest will try again automatically, or you can "
                "check for updates manually from the main menu.",
            )

    def _come_forward(self) -> None:
        def arrived() -> None:
            self._arrived_at = time.monotonic()
            self.app._record_update_event("Came to the front of another program.")

        try:
            window = pygame.display.get_wm_info().get("window")
        except Exception:
            self.app._record_update_event("No window to bring to the front.")
            return
        self._coming_forward = ComingForward(window, arrived)
        self._coming_forward.step()

    def _say_held_message(self) -> None:
        """Say a startup message once the window has been read out."""
        due = self._arrived_at + HELD_MESSAGE_DELAY_S
        if self._held_message and time.monotonic() >= max(self._held_message[0], due):
            text = self._held_message[1]
            self._held_message = None
            self._quiet_until = time.monotonic() + QUIET_AFTER_FAILURE_S
            self.app.speech.say(text, priority=True, interrupt=False)

    def start_update_check(self, manual: bool) -> None:
        """Start a GitHub release check in the background."""
        if not self._self_update_supported:
            if manual:
                self.app.speech.say(
                    "Automatic updating is only available in the installed Windows app.",
                    priority=True,
                )
            return

        if self.app.state.mode == "UPDATING":
            if manual:
                self.app.speech.say(self._update_status, priority=True)
            return

        if self._update_check_thread and self._update_check_thread.is_alive():
            if manual:
                self.app.speech.say("Already checking for updates.", priority=True)
            return

        self._update_error_message = ""
        self._update_status = "Checking GitHub for updates."
        self.app._record_update_event(
            f"Starting update check from version {__version__}. "
            f"Manual check: {'yes' if manual else 'no'}."
        )
        self._update_check_thread = threading.Thread(
            target=self._check_for_updates_worker,
            args=(manual,),
            daemon=True,
        )
        self._update_periodic_last_check = time.monotonic()
        self._update_check_thread.start()
        if manual:
            self.app.speech.say("Checking for updates.", priority=True)

    def _check_for_updates_worker(self, manual: bool) -> None:
        """Worker that queries the latest GitHub release."""
        try:
            outcome = update_manager.check_for_update(
                current_version=__version__,
                portable=self._portable_update_mode,
                url=update_manager.get_configured_release_url(),
            )
            if isinstance(outcome, update_manager.UpdateUpToDate):
                result = {"status": "up_to_date", "manual": manual}
            else:
                result = {
                    "status": "update_available",
                    "manual": manual,
                    "version": outcome.version,
                    "release": outcome.release,
                    "asset": outcome.asset,
                    "asset_kind": "portable zip" if self._portable_update_mode else "installer",
                }
        except update_manager.UpdateNoAssetError as e:
            result = {
                "status": "missing_asset",
                "manual": manual,
                "version": e.version,
                "asset_kind": e.kind or ("portable zip" if self._portable_update_mode else "installer"),
            }
        except update_manager.UpdateHttpError as e:
            message = f"GitHub returned HTTP {e.status_code}." if e.status_code else str(e)
            result = {"status": "error", "manual": manual, "message": message, "traceback": traceback.format_exc()}
        except update_manager.UpdateInvalidResponseError as e:
            result = {
                "status": "error",
                "manual": manual,
                "message": f"Unexpected response from GitHub: {e}",
                "traceback": traceback.format_exc(),
            }
        except update_manager.UpdateNetworkError as e:
            message = str(e)
            if "certificate verify failed" in message.lower():
                message = (
                    "Secure connection to GitHub could not be verified. "
                    "Check your Windows date and time, antivirus web filtering, or network certificate settings."
                )
            result = {"status": "error", "manual": manual, "message": message, "traceback": traceback.format_exc()}
        except Exception as e:
            result = {
                "status": "error",
                "manual": manual,
                "message": str(e),
                "traceback": traceback.format_exc(),
            }

        with self._update_lock:
            self._update_check_result = result

    def _begin_pending_update_if_ready(self) -> None:
        """Start a deferred update once the user returns to the main menu."""
        if self.app.state.mode != "MENU":
            return
        if not self._pending_update_release:
            return

        payload = self._pending_update_release
        self._pending_update_release = None
        self.app._record_update_event(
            f"Resuming deferred update for version {payload.get('version', 'unknown')} "
            "now that user is at main menu."
        )
        self._begin_update_download(payload)

    def begin_pending_update_if_ready(self) -> None:
        """Public entry point used when the app returns to the main menu."""
        self._begin_pending_update_if_ready()

    def _begin_update_download(self, payload: dict) -> None:
        """Start downloading a discovered installer update."""
        if self.app.state.mode == "UPDATING":
            return

        version = payload["version"]
        asset = payload["asset"]
        download_url = str(asset.get("browser_download_url") or "")
        self.app.state.mode = "UPDATING"
        self._update_downloaded_bytes = 0
        self._update_total_bytes = int(asset.get("size", 0) or 0)
        self._last_spoken_download_milestone = 0
        self._update_status = (
            f"Update available: KeyQuest {version}. Downloading and installing now. "
            "Keyboard and mouse input are disabled in KeyQuest during the update."
        )
        self.app.speech.say(
            f"Update available. Downloading and installing KeyQuest version {version} now. "
            "KeyQuest input is disabled during the update.",
            priority=True,
            protect_seconds=3.5,
        )
        self.app._record_update_event(
            f"Starting update download for version {version}. "
            f"Asset: {asset.get('name', 'unknown')}. URL: {download_url or 'missing'}."
        )

        self._update_download_thread = threading.Thread(
            target=self._download_update_worker,
            args=(payload,),
            daemon=True,
        )
        self._update_download_thread.start()

    def _download_update_worker(self, payload: dict) -> None:
        """Worker that downloads the update installer."""
        try:
            version = payload["version"]
            asset = payload["asset"]
            release = payload.get("release", {})
            asset_name = str(asset.get("name") or "")
            download_url = asset.get("browser_download_url")
            if not download_url:
                raise RuntimeError("Release installer did not include a download URL.")

            destination = (
                update_manager.get_updates_dir() / update_manager.build_portable_zip_filename(version)
                if self._portable_update_mode
                else update_manager.get_updates_dir() / update_manager.build_installer_filename(version)
            )

            def _progress(downloaded: int, total: int) -> None:
                with self._update_lock:
                    self._update_downloaded_bytes = downloaded
                    self._update_total_bytes = total
                    if total > 0:
                        percent = int((downloaded / total) * 100)
                        self._update_status = f"Downloading update: {percent}% complete."
                    else:
                        self._update_status = f"Downloading update: {downloaded // 1024} KB received."

            if destination.exists():
                try:
                    destination.unlink()
                except OSError:
                    pass
            installer_path = update_manager.download_file(
                download_url,
                destination,
                progress_callback=_progress,
            )

            sha256_asset = update_manager.select_sha256_asset(release, asset_name)
            if sha256_asset:
                self.app._record_update_event("Verifying download integrity via SHA-256.")
                expected_hash = update_manager.fetch_sha256_for_asset(sha256_asset)
                if expected_hash:
                    if not update_manager.verify_file_sha256(installer_path, expected_hash):
                        raise RuntimeError(
                            "Downloaded file did not match the expected SHA-256 hash. "
                            "The file may be corrupted. Please try again."
                        )
                    self.app._record_update_event("SHA-256 verification passed.")
                else:
                    # Fail closed.  The release advertises a checksum for this
                    # asset, so being unable to read it means we cannot verify
                    # what we just downloaded -- that is a reason to stop, not
                    # to apply it anyway.
                    raise RuntimeError(
                        "This release publishes a SHA-256 checksum, but it could not be "
                        "downloaded, so the update file could not be verified. "
                        "Please try again."
                    )
            else:
                # Fail closed.  Every release the CI publishes carries a
                # .sha256 sidecar, so its absence means either a malformed
                # release or a response that is not what we asked for. Applying
                # an unverifiable payload is the one outcome worth refusing.
                raise RuntimeError(
                    "This release does not publish a SHA-256 checksum, so the update "
                    "file could not be verified. Please install the update manually "
                    "from the KeyQuest releases page."
                )

            result = {"status": "downloaded", "version": version, "download_path": str(installer_path)}
        except Exception as e:
            result = {
                "status": "error",
                "message": str(e),
                "traceback": traceback.format_exc(),
            }

        with self._update_lock:
            self._update_download_result = result

    def poll_update_work(self) -> None:
        """Process any completed update background work on the main thread."""
        if self._coming_forward and not self._coming_forward.step():
            self._coming_forward = None
        self._say_held_message()
        check_result = None
        download_result = None
        fallback_result = None
        quiet = self._held_message is not None or time.monotonic() < self._quiet_until
        with self._update_lock:
            if self._update_check_result is not None and not quiet:
                check_result = self._update_check_result
                self._update_check_result = None
            if self._update_download_result is not None:
                download_result = self._update_download_result
                self._update_download_result = None
            if self._fallback_apply_result is not None:
                fallback_result = self._fallback_apply_result
                self._fallback_apply_result = None

        self._announce_download_progress_milestone()

        if check_result is not None:
            self._handle_update_check_result(check_result)
        if download_result is not None:
            self._handle_update_download_result(download_result)
        if fallback_result is not None:
            if fallback_result.get("status") == "ready":
                self._fallback_apply(Path(fallback_result["path"]), fallback_result["version"])
            else:
                self.app._record_update_error(
                    f"Fallback download failed: {fallback_result.get('message', 'unknown error')}",
                    tb_str=fallback_result.get("traceback"),
                )
                self.app.state.mode = "MENU"
                self._update_status = "Update failed. Please update manually."
                self.app.speech.say(
                    "The update download failed. "
                    "Please download and install KeyQuest manually from the website.",
                    priority=True,
                )
                self.app.main_menu.announce_current()

        now = time.monotonic()
        if (
            self._self_update_supported
            and self.app.state.mode != "UPDATING"
            and not (self._update_check_thread and self._update_check_thread.is_alive())
            and not (self._update_download_thread and self._update_download_thread.is_alive())
            and now - self._update_periodic_last_check >= UPDATE_PERIODIC_INTERVAL_S
        ):
            self.start_update_check(manual=False)

        if self._pending_update_release:
            self._begin_pending_update_if_ready()

    def _announce_download_progress_milestone(self) -> None:
        """Speak each newly reached download quarter once from the main thread."""
        if self.app.state.mode != "UPDATING" or self._update_total_bytes <= 0:
            return

        reached = 0
        for milestone in (25, 50, 75):
            if self._update_downloaded_bytes * 100 >= self._update_total_bytes * milestone:
                reached = milestone

        if reached <= self._last_spoken_download_milestone:
            return

        self._last_spoken_download_milestone = reached
        self.app.speech.say(f"{reached} percent.", interrupt=False)

    def maybe_check_from_main_menu(self, recheck_min_s: int) -> None:
        """Kick off a background re-check after returning to the main menu."""
        if (
            self._self_update_supported
            and time.monotonic() - self._update_periodic_last_check >= recheck_min_s
            and not (self._update_check_thread and self._update_check_thread.is_alive())
            and self.app.state.mode != "UPDATING"
        ):
            self.start_update_check(manual=False)

    def _handle_update_check_result(self, result: dict) -> None:
        """Handle update-check completion."""
        status = result.get("status")
        manual = bool(result.get("manual"))

        if status == "up_to_date":
            self._update_status = "KeyQuest is up to date."
            self.app._record_update_event(
                f"Update check completed. No newer release was found than {__version__}."
            )
            if manual:
                self.app.speech.say("KeyQuest is up to date.", priority=True)
            return

        if status == "missing_asset":
            asset_kind = result.get("asset_kind", "update file")
            self._update_status = f"An update was found, but no {asset_kind} asset was attached to the release."
            self.app._record_update_event(
                f"Update check found version {result.get('version', 'unknown')}, "
                f"but no {asset_kind} asset was attached to the release."
            )
            if manual:
                self.app.speech.say(
                    f"An update was found, but the release does not include the expected {asset_kind} yet.",
                    priority=True,
                )
            return

        if status == "error":
            self._update_error_message = result.get("message", "Unknown update error.")
            self._update_status = "Update check failed."
            self.app._record_update_event(
                f"Update check failed: {self._update_error_message}"
            )
            if not manual:
                # A background check fires every 4 hours regardless of what the
                # user is doing.  A network blip must not pull them out of a
                # game, clobber the clipboard, or open a modal dialog.  Log it
                # and stay quiet; a manual check still gets the full recovery
                # flow below.
                return
            self.app.state.mode = "MENU"
            self.app.speech.say(f"Update check failed. {self._update_error_message}", priority=True)
            self.app._offer_update_failure_recovery(
                self._update_error_message,
                tb_str=result.get("traceback", ""),
            )
            return

        if status != "update_available":
            return

        self.app._record_update_event(
            f"Update available: current version {__version__}, new version {result.get('version', 'unknown')}."
        )
        if self.app.state.mode == "MENU":
            self._begin_update_download(result)
            return

        self.app._record_update_event(
            f"Update to version {result.get('version', 'unknown')} deferred "
            f"(mode={self.app.state.mode}). "
            "Will install when user returns to main menu."
        )
        self._pending_update_release = result
        self._pending_update_manual = manual

    def _handle_update_download_result(self, result: dict) -> None:
        """Handle update download completion."""
        status = result.get("status")
        if status == "error":
            self._update_error_message = result.get("message", "Unknown update download error.")
            self._update_status = "Update download failed."
            self.app.state.mode = "MENU"
            self.app.speech.say(f"Update download failed. {self._update_error_message}", priority=True)
            self.app._offer_update_failure_recovery(
                self._update_error_message,
                tb_str=result.get("traceback", ""),
            )
            self.app.main_menu.announce_current()
            return

        if status == "downloaded":
            self.app._record_update_event(
                f"Update download finished for version {result.get('version', 'unknown')}. "
                f"Staged file: {result.get('download_path', '')}"
            )
            self._launch_downloaded_update(result["download_path"], result["version"])

    def _fallback_apply(self, p: Path, version: str) -> None:
        """Apply the update at path *p* directly, bypassing the launcher helper.

        Both layouts run silently with no visible window (spawned via
        ``bat_launcher_creationflags``) and relaunch KeyQuest themselves:
        - Installer: a silent ``/VERYSILENT`` installer-fallback ``.bat``.
        - Portable: a pure-``.bat`` extractor (tar + robocopy, no PowerShell).
        """
        self.app._record_update_event(
            f"Applying direct fallback for version {version}: {p}."
        )
        try:
            app_exe_path = (
                sys.executable
                if getattr(sys, "frozen", False)
                else os.path.join(get_app_dir(), "KeyQuest.exe")
            )
            creationflags = bat_launcher_creationflags()
            if self._portable_update_mode:
                backup_zip = self._create_rollback_backup(version)
                bat_path = update_manager.create_portable_fallback_bat(
                    zip_path=p,
                    app_dir=get_app_dir(),
                    app_exe_path=app_exe_path,
                    current_pid=os.getpid(),
                    backup_zip_path=backup_zip,
                )
                self.app._record_update_event(
                    f"Portable fallback bat launched for version {version}. App will now exit."
                )
            else:
                bat_path = update_manager.create_installer_fallback_bat(
                    installer_path=p,
                    app_dir=get_app_dir(),
                    app_exe_path=app_exe_path,
                )
                self.app._record_update_event(
                    f"Silent installer fallback bat launched for version {version}. App will now exit."
                )
            # Marker and progress are written BEFORE the helper starts. The
            # installer fallback waits about three seconds and then runs Inno
            # with /FORCECLOSEAPPLICATIONS, while the poll below runs for four,
            # so doing this afterwards let the installer close the app first and
            # lose both the marker and the user's progress.
            self._write_marker_or_warn(version)
            self.app.save_progress()

            proc = subprocess.Popen(
                update_manager.quote_bat_command(bat_path),
                creationflags=creationflags,
                close_fds=True,
            )

            # Watch for an immediate death before committing to sys.exit(0).
            # This is the LAST fallback layer: if the bat dies instantly (parse
            # error, bad path, corrupt script) and we exit anyway, no updater
            # remains to restart the app and the user is left with nothing
            # running.  The primary launcher has always polled; this did not.
            _poll_deadline = time.monotonic() + 4.0
            while time.monotonic() < _poll_deadline:
                time.sleep(0.1)
                if proc.poll() is not None:
                    # A zero exit is a finished helper, not a dead one. The
                    # installer fallback waits ~3s and can legitimately complete
                    # inside this 4s window, and treating that as failure would
                    # delete the marker for an update that actually applied.
                    if proc.returncode == 0:
                        self.app._record_update_event(
                            f"Fallback helper for version {version} completed within the "
                            "startup poll window. Treating as applied."
                        )
                        break
                    raise RuntimeError(
                        f"fallback helper exited immediately with return code {proc.returncode} "
                        f"(launcher: {bat_path})"
                    )

            self._update_status = (
                f"Applying the KeyQuest {version} update now. "
                "KeyQuest will restart automatically."
            )
            self.app.speech.say(
                f"Running the KeyQuest {version} update directly. "
                "KeyQuest will now close. It will restart automatically after the update.",
                priority=True,
                protect_seconds=3.5,
            )
            pygame.time.wait(750)
            # Unload Tolk explicitly before pygame quits (CLAUDE.md), as
            # _quit_app does; this exit used to skip it.
            try:
                self.app.speech.shutdown()
            except Exception:
                pass  # a failed unload must not turn a good update into a failure
            pygame.quit()
            sys.exit(0)
        except SystemExit:
            raise
        except Exception as e:
            self.app._record_update_error(
                f"Direct fallback also failed for version {version}. {e}",
                tb_str=traceback.format_exc(),
            )
            # The marker is now written before the helper starts, so clear it
            # when we end up back here: the app is still running, no update is
            # pending, and a stale marker would make the next launch announce a
            # failure that never happened.
            try:
                (Path(get_app_dir()) / "pending_update.json").unlink(missing_ok=True)
            except OSError:
                pass
            self.app.state.mode = "MENU"
            self._update_status = "Update failed. Please update manually."
            self.app.speech.say(
                "The automatic updater and the direct fallback both failed. "
                "Please download and install KeyQuest manually from the website.",
                priority=True,
            )
            self.app.main_menu.announce_current()

    def _fallback_run_update_direct(self, download_path: str, version: str) -> None:
        """Entry point when the launcher helper fails.

        If the downloaded file still exists, apply it immediately.
        Otherwise kick off a background re-download to ~/Downloads/ and apply
        once the download completes.
        """
        p = Path(download_path)
        if p.exists():
            self._fallback_apply(p, version)
            return

        self.app._record_update_error(
            f"Fallback: downloaded file {download_path} no longer exists for version {version}. "
            "Will re-download to user Downloads folder.",
            tb_str=None,
        )
        self._update_status = "Re-downloading update to your Downloads folder."
        self._update_downloaded_bytes = 0
        self._update_total_bytes = 0
        self._last_spoken_download_milestone = 0
        self.app.speech.say(
            "The update file is missing. Re-downloading to your Downloads folder now.",
            priority=True,
        )
        t = threading.Thread(
            target=self._fallback_download_worker,
            args=(version,),
            daemon=True,
        )
        t.start()

    def _fallback_download_worker(self, version: str) -> None:
        """Background thread: download the latest release to ~/Downloads/ then signal apply."""
        try:
            # Ask Windows where Downloads is (CLAUDE.md): with OneDrive folder
            # backup the home-folder guess is a different, unannounced place.
            downloads_dir = diagnostics.default_output_dir()
            downloads_dir.mkdir(parents=True, exist_ok=True)

            release = update_manager.fetch_latest_release(
                url=update_manager.get_configured_release_url()
            )
            if self._portable_update_mode:
                asset = update_manager.select_portable_asset(release)
            else:
                asset = update_manager.select_installer_asset(release)

            if not asset:
                raise RuntimeError(
                    "No suitable asset found in the latest GitHub release."
                )

            download_url = asset.get("browser_download_url")
            if not download_url:
                raise RuntimeError("Asset has no download URL.")

            asset_name = str(asset.get("name") or (
                update_manager.build_portable_zip_filename(version)
                if self._portable_update_mode
                else update_manager.build_installer_filename(version)
            ))
            dest = downloads_dir / asset_name

            def _progress(downloaded: int, total: int) -> None:
                with self._update_lock:
                    self._update_downloaded_bytes = downloaded
                    self._update_total_bytes = total
                    if total > 0:
                        pct = int((downloaded / total) * 100)
                        self._update_status = f"Re-downloading update: {pct}% complete."
                    else:
                        self._update_status = f"Re-downloading update: {downloaded // 1024} KB."

            if dest.exists():
                try:
                    dest.unlink()
                except OSError:
                    pass
            update_manager.download_file(download_url, dest, progress_callback=_progress)

            # This path had no integrity check at all, which meant the one route
            # that had already failed once got the least verification.  It also
            # matters more here: download_file's truncation guard only works when
            # the server sends Content-Length, so on a chunked or truncated
            # response the hash is the only backstop.
            sha256_asset = update_manager.select_sha256_asset(release, asset_name)
            if sha256_asset:
                self.app._record_update_event(
                    "Verifying re-downloaded file integrity via SHA-256."
                )
                expected_hash = update_manager.fetch_sha256_for_asset(sha256_asset)
                if not expected_hash:
                    raise RuntimeError(
                        "This release publishes a SHA-256 checksum, but it could not be "
                        "downloaded, so the re-downloaded file could not be verified."
                    )
                if not update_manager.verify_file_sha256(dest, expected_hash):
                    raise RuntimeError(
                        "The re-downloaded file did not match the expected SHA-256 hash. "
                        "The file may be corrupted."
                    )
                self.app._record_update_event("SHA-256 verification passed.")
            else:
                raise RuntimeError(
                    "This release does not publish a SHA-256 checksum, so the "
                    "re-downloaded file could not be verified."
                )

            result: dict = {"status": "ready", "path": str(dest), "version": version}
        except Exception as e:
            result = {
                "status": "error",
                "message": str(e),
                "traceback": traceback.format_exc(),
                "version": version,
            }

        with self._update_lock:
            self._fallback_apply_result = result

    def _write_marker_or_warn(self, version: str) -> bool:
        """Write the post-restart marker, telling the user if it could not be written.

        The marker is how the next launch discovers a silent apply failure and
        announces it.  Logging a failed write to the local file only is no use
        to a blind user who will never see it, so this says it out loud: if the
        update then fails, nothing else is going to tell them.
        """
        if update_manager.write_pending_update_marker(get_app_dir(), version):
            return True

        self.app._record_update_error(
            f"Could not write pending_update.json for version {version}; "
            "a failed update will not be detected on next launch.",
            tb_str=None,
        )
        self.app.speech.say(
            "KeyQuest could not save an update check file. The update will still "
            "run, but if it fails, KeyQuest will not be able to tell you on the "
            "next start. If KeyQuest is still on the old version afterwards, "
            "please check for updates again.",
            priority=True,
            protect_seconds=4.0,
        )
        return False

    def _create_rollback_backup(self, version: str):
        """Snapshot the current portable install so a failed update can roll back.

        Best-effort: a failed or skipped backup never blocks the update. Returns
        the backup ZIP path, or ``None`` when no snapshot could be created.

        Cached per run.  When the primary launcher fails to generate, the direct
        fallback runs next and would otherwise rebuild the snapshot and speak
        "Creating a safety backup before updating." a second time.
        """
        cached = getattr(self, "_rollback_backup_zip", None)
        if cached is not None:
            self.app._record_update_event(f"Reusing rollback backup at {cached}.")
            return cached

        self.app.speech.say(
            "Creating a safety backup before updating.",
            priority=True,
            protect_seconds=2.0,
        )
        self.app._record_update_event(
            f"Creating rollback backup of version {__version__} before applying update to {version}."
        )
        backup_zip = update_manager.create_app_backup_zip(get_app_dir(), __version__)
        if backup_zip:
            self.app._record_update_event(f"Rollback backup created at {backup_zip}.")
            self._rollback_backup_zip = backup_zip
        else:
            self.app._record_update_event(
                "Rollback backup could not be created; continuing without a rollback snapshot."
            )
        return backup_zip

    def _launch_downloaded_update(self, download_path: str, version: str) -> None:
        """Launch the correct update handoff and then exit the app."""
        app_exe_path = (
            sys.executable if getattr(sys, "frozen", False) else os.path.join(get_app_dir(), "KeyQuest.exe")
        )
        # Generating the launcher is inside the recovery path, not before it.
        # Writing the .bat can fail on its own (unwritable staging dir, disk
        # full, the target name occupied); when that escaped, neither direct
        # apply nor re-download was ever attempted and the exception propagated
        # out of poll_update_work.
        try:
            if self._portable_update_mode:
                backup_zip = self._create_rollback_backup(version)
                launcher_path = update_manager.create_portable_update_launcher(
                    zip_path=Path(download_path),
                    app_dir=get_app_dir(),
                    app_exe_path=app_exe_path,
                    current_pid=os.getpid(),
                    backup_zip_path=backup_zip,
                )
            else:
                launcher_path = update_manager.create_update_launcher(
                    installer_path=Path(download_path),
                    app_dir=get_app_dir(),
                    app_exe_path=app_exe_path,
                    current_pid=os.getpid(),
                )
        except Exception as e:
            self.app._record_update_error(
                f"Could not prepare the update launcher for version {version}. {e}",
                tb_str=traceback.format_exc(),
            )
            self._fallback_run_update_direct(download_path, version)
            return

        self.app._record_update_event(
            f"Prepared update launcher for version {version}. "
            f"Downloaded file: {download_path}. Launcher: {launcher_path}."
        )

        creationflags = bat_launcher_creationflags()
        startupinfo = None
        if os.name == "nt":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = 0

        try:
            proc = subprocess.Popen(
                update_manager.quote_bat_command(launcher_path),
                creationflags=creationflags,
                close_fds=True,
                startupinfo=startupinfo,
            )
        except Exception as e:
            self.app._record_update_error(
                f"Unable to launch the update helper for version {version}. {e}",
                tb_str=traceback.format_exc(),
            )
            self._fallback_run_update_direct(download_path, version)
            return

        _poll_deadline = time.monotonic() + 4.0
        while time.monotonic() < _poll_deadline:
            time.sleep(0.1)
            if proc.poll() is not None:
                _rc = proc.returncode
                self.app._record_update_error(
                    f"Update helper for version {version} exited unexpectedly within 4 seconds "
                    f"(return code {_rc}). Launcher: {launcher_path}. Attempting direct fallback.",
                    tb_str=None,
                )
                self._fallback_run_update_direct(download_path, version)
                return

        action_text = "Installing" if not self._portable_update_mode else "Applying portable update for"
        self._update_status = (
            f"{action_text} KeyQuest {version}. KeyQuest will restart automatically. "
            f"If it does not restart, download the installer from the GitHub releases page."
        )
        self.app._record_update_event(
            f"Update helper launched for version {version}. "
            "KeyQuest will now exit and wait for the launcher to install and restart the app."
        )
        self._write_marker_or_warn(version)
        self.app.save_progress()
        self.app.speech.say(
            f"{action_text} KeyQuest version {version}. KeyQuest will restart automatically. "
            "If KeyQuest does not restart, please download the latest installer from the website.",
            priority=True,
            protect_seconds=3.5,
        )
        pygame.time.wait(750)
        # Unload Tolk explicitly before pygame quits (CLAUDE.md), as _quit_app
        # does; this exit used to skip it.
        try:
            self.app.speech.shutdown()
        except Exception:
            pass  # a failed unload must not turn a good update into a failure
        pygame.quit()
        sys.exit(0)
