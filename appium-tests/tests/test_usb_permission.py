"""Replay Appium setup, confirmation scrolling and delayed USB dialogs."""

from contextlib import contextmanager
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from selenium.common import StaleElementReferenceException, TimeoutException
from selenium.common.exceptions import WebDriverException

from vendroid import actions, fixtures, utils


class AndroidSessionTest(unittest.TestCase):
    def test_one_vm_connection_resets_the_app_before_each_case_and_quits_once(self):
        session = Mock()
        connect = contextmanager(fixtures.android_session.__wrapped__)
        case = contextmanager(fixtures.driver.__wrapped__)
        with (
            patch.object(fixtures, "start_android_session", return_value=session) as start,
            patch.multiple(fixtures.Config, LOGCAT_DIR=None, DISABLE_SETUP=False, DISABLE_SHUTDOWN=False),
            connect(Mock()) as connection,
        ):
            for _ in range(2):
                with case(connection, Mock()) as driver:
                    self.assertIs(driver, session)
            start.assert_called_once()
            session.quit.assert_not_called()
            self.assertEqual(2, session.terminate_app.call_count)
            self.assertEqual(["mobile: clearApp", "mobile: startActivity"] * 2,
                             [args[0] for args, _ in session.execute_script.call_args_list])
        session.quit.assert_called_once()

    def test_reset_failure_blocks_a_case_instead_of_reusing_stale_state(self):
        session = Mock()
        session.execute_script.side_effect = WebDriverException("reset failed")
        case = contextmanager(fixtures.driver.__wrapped__)
        with patch.multiple(fixtures.Config, LOGCAT_DIR=None, DISABLE_SETUP=False, DISABLE_SHUTDOWN=False):
            with self.assertRaisesRegex(WebDriverException, "reset failed"), case(session, Mock()):
                self.fail("Case started with stale app state")
        session.terminate_app.assert_called_once_with(fixtures.package_name)
        session.quit.assert_not_called()

    def test_only_a_slow_settings_helper_retries_before_the_test_starts(self):
        error = WebDriverException("Appium Settings app is not running after 5000ms")
        session = Mock()
        with patch.object(utils.appium.webdriver, "Remote", side_effect=[error, session]) as start:
            self.assertIs(session, utils.start_android_session(options=Mock(), client_config=Mock()))
            self.assertEqual(2, start.call_count)

    def test_another_error_or_second_timeout_blocks_the_test(self):
        timeout = WebDriverException("Appium Settings app is not running after 5000ms")
        for error, attempts in ((WebDriverException("Android device offline"), 1), (timeout, 2)):
            with self.subTest(error=error), patch.object(utils.appium.webdriver, "Remote", side_effect=error) as start:
                with self.assertRaises(WebDriverException) as raised:
                    utils.start_android_session(options=Mock(), client_config=Mock())
                self.assertIs(error, raised.exception)
                self.assertEqual(attempts, start.call_count)


class WriteTimingTest(unittest.TestCase):
    def test_times_the_existing_write_including_the_optional_service_capture(self):
        from tests import test_qemu

        driver, recording = Mock(), Mock()
        with (patch.object(test_qemu, "monotonic", side_effect=[10, 21.1234]),
              patch.object(actions, "confirm_lay_flat_sheet") as prompt,
              patch.object(actions, "wait_for_success") as success):
            self.assertEqual(test_qemu.wait_for_write(driver, recording), 11.123)
        prompt.assert_called_once_with(driver)
        recording.capture_active_service.assert_called_once_with()
        success.assert_called_once_with(driver, timeout=240)

    def test_failed_write_never_returns_a_timing_or_repeats_the_action(self):
        from tests import test_qemu

        button = Mock()
        with (patch.object(test_qemu, "wait_for_element", return_value=button),
              patch.object(actions, "confirm_lay_flat_sheet"),
              patch.object(actions, "wait_for_success", side_effect=TimeoutException("write stalled")),
              self.assertRaisesRegex(TimeoutException, "write stalled")):
            test_qemu.complete_operation(Mock(), "Repair")
        button.click.assert_called_once_with()


class GuestUsbAttachmentTest(unittest.TestCase):
    added = (b"1008 1447 D UsbHostManager: Added device UsbDevice[mName=/dev/bus/usb/004/015,"
             b"mVendorId=18164,mProductName=QEMU USB HARDDRIVE,mVersion=0.00]\n")

    def test_old_address_removal_and_unrelated_device_do_not_unblock_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "test.log"
            log.write_bytes(self.added)
            with self.assertRaisesRegex(TimeoutError, "Android did not announce"):
                with utils.guest_usb_attachment(log, timeout=0):
                    with log.open("ab") as stream:
                        stream.write(b"UsbHostManager: Removed device at /dev/bus/usb/004/015: QEMU USB HARDDRIVE\n")
                        stream.write(self.added.replace(b"HARDDRIVE", b"TABLET"))

    def test_delayed_attachment_can_span_log_reads(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "test.log"
            log.write_bytes(self.added)
            fresh = self.added.replace(b"004/015", b"004/016")

            def finish_entry(seconds):
                if seconds == 0.25:
                    with log.open("ab") as stream:
                        stream.write(fresh[60:])

            with patch.object(utils.time, "sleep", side_effect=finish_entry) as pause:
                with utils.guest_usb_attachment(log, timeout=1):
                    with log.open("ab") as stream:
                        stream.write(fresh[:60])
            self.assertEqual(pause.call_args_list, [call(0.25), call(3)])

    def test_failure_during_hotplug_is_reported_immediately(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "test.log"
            log.touch()
            with self.assertRaisesRegex(RuntimeError, "QMP failed"):
                with utils.guest_usb_attachment(log, timeout=0):
                    raise RuntimeError("QMP failed")

    def test_restart_overlaps_only_a_confirmed_attachment_and_never_shortens_the_probe(self):
        from tests import test_qemu

        for startup in (0.75, 4):
            with self.subTest(startup=startup), tempfile.TemporaryDirectory() as directory:
                log = Path(directory) / "test.log"
                log.touch()
                clock = [0.0]
                events = []
                driver, qemu, button = Mock(), Mock(), Mock()
                drive = test_qemu.ValidationDrive(qemu, Path(directory) / "disk", "disk", "xhci.0", log)

                def sleep(seconds):
                    clock[0] += seconds
                    if clock[0] == 0.25:
                        events.append("announced")
                        log.write_bytes(self.added)

                def activate(package):
                    events.append("restart")
                    clock[0] += startup

                driver.activate_app.side_effect = activate
                driver.find_elements.return_value = [button]
                button.click.side_effect = lambda: events.append(("select", clock[0]))
                with (patch.object(utils.time, "sleep", side_effect=sleep),
                      patch.object(utils.time, "monotonic", side_effect=lambda: clock[0]),
                      patch.object(test_qemu.app, "select_first_usb_device_if_multiple") as select,
                      patch.object(test_qemu.app, "grant_usb_permission") as grant):
                    test_qemu.restart_and_scan(driver, drive)
                self.assertEqual(events, ["announced", "restart", ("select", 0.25 + max(startup, 3))])
                qemu.add_managed_usb_drive.assert_called_once()
                self.assertTrue(drive.attached)
                driver.terminate_app.assert_called_once_with(test_qemu.package_name)
                select.assert_called_once_with(driver)
                grant.assert_called_once_with(driver)

    def test_no_restart_on_timeout_and_serial_fallback_without_an_android_log(self):
        restart = Mock()
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "test.log"
            log.touch()
            with self.assertRaises(TimeoutError):
                with utils.guest_usb_attachment(log, timeout=0, during_probe=restart):
                    pass
            restart.assert_not_called()
        with patch.object(utils.time, "sleep", side_effect=lambda seconds: restart.assert_not_called()) as pause:
            with utils.guest_usb_attachment(None, during_probe=restart):
                pass
        pause.assert_called_once_with(3)
        restart.assert_called_once_with()

    def test_one_placeholder_swap_keeps_independent_test_drives_and_a_fresh_restore_event(self):
        from tests import test_qemu

        bus_lease = contextmanager(test_qemu.validation_bus.__wrapped__)
        drive_lease = contextmanager(test_qemu.validation_drive.__wrapped__)
        with tempfile.TemporaryDirectory() as directory:
            log, events = Path(directory) / "case.log", Path(directory) / "usb-host.log"
            log.touch()
            events.write_bytes(self.added)
            qemu, request = Mock(), Mock()
            request.param = 4096
            request.session.testsfailed = 0
            qemu.get_block_device.return_value = {"inserted": {"image": {"filename": "base", "format": "qcow2"}}}
            qemu.add_managed_usb_drive.side_effect = lambda *a, **kw: log.write_bytes(log.read_bytes() + self.added)
            qemu.add_usb_drive.side_effect = lambda *a, **kw: events.write_bytes(events.read_bytes() + self.added)
            with (patch.dict("os.environ", {"VENDROID_USB_LOG": str(events)}),
                  patch.object(utils.time, "sleep") as pause, bus_lease(qemu, request) as bus):
                with drive_lease(qemu, request, bus, log) as first:
                    first.path.write_bytes(b"dirty")
                self.assertFalse(first.path.exists())
                with drive_lease(qemu, request, bus, log) as second:
                    self.assertNotEqual(first.path, second.path)
                    self.assertEqual(second.path.read_bytes(), bytes(4096))
                qemu.add_usb_drive.assert_not_called()
            self.assertEqual(2, qemu.add_managed_usb_drive.call_count)
            self.assertEqual(3, qemu.detach_usb_drive.call_count)
            qemu.add_usb_drive.assert_called_once_with(test_qemu.Config.QEMU_USB_DEV_ID,
                                                       bus=test_qemu.Config.QEMU_USB_BUS,
                                                       file="base", format="qcow2")
            self.assertEqual(pause.call_args_list, [call(3), call(3), call(3)])

    def test_disposable_guest_with_a_failed_test_does_not_receive_another_stick(self):
        from tests import test_qemu

        qemu, request = Mock(), Mock()
        qemu.get_block_device.return_value = {"inserted": {"image": {"filename": "base", "format": "qcow2"}}}
        with (patch.dict("os.environ", {"VENDROID_USB_LOG": "offline.log"}),
              contextmanager(test_qemu.validation_bus.__wrapped__)(qemu, request)):
            request.session.testsfailed = 1
        qemu.add_usb_drive.assert_not_called()


class CaptureSettingsTest(unittest.TestCase):
    def test_restore_both_explicit_and_unset_indicators(self):
        driver = Mock()
        saved = {}
        with patch.object(utils, "run_adb_command", side_effect=[
            {"stdout": "1\n"}, {}, {"stdout": "null\n"}, {}, {}, {},
        ]) as command:
            utils.hide_touch_indicators(driver, saved)
            self.assertEqual({"pointer_location": "1", "show_touches": "null"}, saved)
            self.assertEqual([], utils.restore_touch_indicators(driver, saved))
        self.assertEqual(command.call_args_list, [
            call(driver, "settings", "get", "system", "pointer_location"),
            call(driver, "settings", "put", "system", "pointer_location", "0"),
            call(driver, "settings", "get", "system", "show_touches"),
            call(driver, "settings", "put", "system", "show_touches", "0"),
            call(driver, "settings", "put", "system", "pointer_location", "1"),
            call(driver, "settings", "delete", "system", "show_touches"),
        ])

    def test_one_failed_restore_does_not_skip_the_other_setting(self):
        saved = {"pointer_location": "1", "show_touches": "0"}
        with patch.object(utils, "run_adb_command", side_effect=[OSError(), {}]) as command:
            errors = utils.restore_touch_indicators(Mock(), saved)
        self.assertEqual(errors, ["pointer_location restore failed: OSError"])
        self.assertEqual(command.call_count, 2)


class ConfirmationScrollTest(unittest.TestCase):
    def test_connected_reader_diagnostics_survive_a_failed_screenshot(self):
        driver = Mock(page_source="<reader/>")
        driver.save_screenshot.side_effect = OSError("capture stopped")
        with tempfile.TemporaryDirectory() as temporary:
            utils.capture_failure_screen(driver, temporary, "card-reader-connected")
            screen = Path(temporary) / "failure-screens/card-reader-connected.xml"
            self.assertEqual("<reader/>", screen.read_text(encoding="utf-8"))
            driver.save_screenshot.assert_called_once_with(str(screen.with_suffix(".png")))

    def test_visible_control_needs_no_scroll(self):
        driver = Mock()
        button = Mock()
        driver.find_elements.return_value = [button]
        self.assertIs(button, actions.reveal_confirmation_control(driver, "ventoyClearButton", direction="up"))
        driver.execute_script.assert_not_called()

    def test_last_swipe_reveals_the_control_even_when_no_more_scrolling_is_possible(self):
        for tag, direction in (("ventoyLunSelectorButton", "down"), ("ventoyAdvancedOptionsButton", "up")):
            with self.subTest(tag=tag):
                driver = Mock()
                button = Mock()
                driver.find_elements.side_effect = [[], [button]]
                driver.execute_script.return_value = False
                with patch.object(actions, "wait_for_element", return_value=Mock(id="content")):
                    self.assertIs(button, actions.reveal_confirmation_control(driver, tag, direction=direction))
                driver.execute_script.assert_called_once_with(
                    "mobile: scrollGesture", {"elementId": "content", "direction": direction, "percent": 0.65},
                )
                driver.find_elements.assert_called_with("xpath", f'//*[@resource-id="{tag}"]')


def _fake_element(*, resource_id="", content_desc="", enabled="true", displayed=True, text=""):
    element = Mock()
    element.is_displayed.return_value = displayed
    element.is_enabled.return_value = enabled == "true"
    attributes = {"resource-id": resource_id, "content-desc": content_desc, "enabled": enabled, "text": text}
    element.get_attribute.side_effect = lambda name: attributes.get(name)
    return element


class BlissScanDialogTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, GITHUB_ACTIONS="true", VENDROID_TEST_USB_BUS="xhci.0"))
        self.driver = Mock()
        self.warning = self.enterContext(patch.object(actions, "print", create=True))
        self.wait = self.enterContext(patch.object(actions, "get_wait"))
        self.wait.return_value.until.side_effect = self.poll
        self.button = _fake_element(resource_id="android:id/aerr_wait", text="Wait")
        self.title = _fake_element(resource_id="android:id/alertTitle", text="Launcher3 isn't responding")

    def poll(self, condition, message="Scan still blocked"):
        for _ in range(4):
            if result := condition(self.driver):
                return result
        raise TimeoutException(message)

    def test_late_lay_flat_prompt_must_be_acknowledged_before_waiting_for_success(self):
        from tests import test_qemu

        reason = _fake_element(resource_id="layFlatExplanation", text="Moving it can disconnect the drive")
        button = _fake_element(resource_id="layFlatSkipButton")
        self.driver.find_elements.side_effect = [[], [], [button], [reason, button]]
        with patch.object(actions, "wait_for_success") as success:
            success.side_effect = lambda *args, **kwargs: button.click.assert_called_once()
            test_qemu.wait_for_write(self.driver)
        success.assert_called_once_with(self.driver, timeout=240)
        self.wait.assert_called_once_with(self.driver, 15)
        button.click.assert_called_once_with()

    def test_missing_or_wrong_lay_flat_reason_never_starts_a_write_or_a_four_minute_wait(self):
        from tests import test_qemu

        button = _fake_element(resource_id="layFlatSkipButton")
        reason = _fake_element(resource_id="layFlatExplanation", text="Continue")
        with patch.object(actions, "wait_for_success") as success:
            self.driver.find_elements.return_value = [button]
            with self.assertRaisesRegex(TimeoutException, "Missing lay-flat"):
                test_qemu.wait_for_write(self.driver)
            self.driver.find_elements.return_value = [reason, button]
            with self.assertRaisesRegex(AssertionError, "must say why"):
                test_qemu.wait_for_write(self.driver)
            success.assert_not_called()
        button.click.assert_not_called()

    def test_lost_continue_response_never_replays_the_write(self):
        reason = _fake_element(resource_id="layFlatExplanation", text="Moving it can disconnect the drive")
        button = _fake_element(resource_id="layFlatSkipButton")
        self.driver.find_elements.return_value = [button, reason]
        button.click.side_effect = StaleElementReferenceException("Lost response")
        with self.assertRaises(StaleElementReferenceException):
            actions.confirm_lay_flat_sheet(self.driver)
        button.click.assert_called_once_with()

    def test_launcher_blocks_a_rescan_until_wait_then_install_is_tapped_once(self):
        install = Mock()
        self.driver.find_elements.side_effect = [[], [self.title, self.button], [install]]
        actions.tap_install_ventoy(self.driver)
        self.wait.assert_called_once_with(self.driver, 15)
        self.button.click.assert_called_once_with()
        install.click.assert_called_once_with()
        self.assertIn("Launcher3 isn't responding", self.warning.call_args.args[0])
        query = call("xpath", '//*[@resource-id="installVentoyCTA"]')
        self.assertEqual(self.driver.find_elements.call_args_list,
                         [query, call("xpath", actions._BLISS_ANR_CONTROLS), query])

    def test_system_ui_alert_over_permission_still_requires_real_grant(self):
        title = _fake_element(resource_id="android:id/alertTitle", text="System UI isn't responding")
        grant = Mock()
        ok = _fake_element(resource_id="android:id/button1")
        granted = _fake_element(content_desc="Permission granted")
        self.driver.find_elements.side_effect = [[grant], [], [title, self.button], [ok], [granted]]
        actions.grant_usb_permission(self.driver)
        grant.click.assert_called_once_with()
        self.button.click.assert_called_once_with()
        ok.click.assert_called_once_with()
        self.assertEqual(self.wait.call_args_list, [call(self.driver, 15)] * 2)
        self.assertEqual(self.driver.find_elements.call_count, 5)

    def test_identity_still_needs_the_matching_version_and_foreground_package(self):
        from tests import test_qemu

        profile = Mock(package=test_qemu.package_name, app_name="Vendroid")
        profile.version.return_value = "0.3.0"
        self.driver.current_package = "com.android.launcher3"
        self.driver.find_elements.side_effect = [[], [self.title, self.button], [Mock()]]
        with patch.object(test_qemu, "configured_version", return_value="0.3.0"), self.assertRaises(AssertionError):
            test_qemu.validation_identity(self.driver, profile)
        self.button.click.assert_called_once_with()
        self.driver.find_elements.assert_called_with("xpath", '//*[@text="Vendroid v0.3.0"]')

    def test_alert_after_selecting_a_drive_does_not_repeat_selection(self):
        row = _fake_element(resource_id="usbDeviceListItem")
        confirmation = _fake_element(resource_id="writeImageButton")
        self.driver.find_elements.side_effect = [[row], [], [self.title, self.button], [confirmation]]
        actions.select_first_usb_device_if_multiple(self.driver)
        self.wait.assert_called_once_with(self.driver, 15)
        row.click.assert_called_once_with()
        self.button.click.assert_called_once_with()

    def test_grant_control_is_required_after_waiting_for_system_ui(self):
        self.driver.find_elements.side_effect = [[], [self.title, self.button], [], [], []]
        with self.assertRaises(TimeoutException):
            actions.grant_usb_permission(self.driver)
        self.button.click.assert_called_once_with()
        self.wait.assert_called_once_with(self.driver, 15)
        self.driver.find_elements.assert_called_with("xpath", '//*[@resource-id="grantUsbPermissionButton"]')

    def test_wait_button_that_goes_stale_is_never_clicked_again(self):
        install = Mock()
        self.button.click.side_effect = StaleElementReferenceException("Android already closed the alert")
        self.driver.find_elements.side_effect = [[], [self.title, self.button], [], [install]]
        self.wait.return_value = utils.get_wait(self.driver, timeout=2, poll_frequency=0.01)
        actions.tap_install_ventoy(self.driver)
        self.button.click.assert_called_once_with()
        install.click.assert_called_once_with()

    def test_a_stuck_system_dialog_cannot_extend_the_deadline_or_confirm_a_grant(self):
        self.driver.find_elements.side_effect = [[], [self.title, self.button], [], [], []]
        with patch.object(actions, "wait_for_scan_element") as grant, self.assertRaises(TimeoutException):
            actions.grant_usb_permission(self.driver)
        self.wait.assert_called_once_with(self.driver, 15)
        grant.return_value.click.assert_called_once_with()
        self.button.click.assert_called_once_with()
        self.warning.assert_called_once()

    def test_never_wait_on_vendroid_or_other_alerts_or_click_close(self):
        for label in ("Vendroid isn't responding", "Appium Settings isn't responding", "System UI keeps stopping"):
            title = _fake_element(resource_id="android:id/alertTitle", text=label)
            self.driver.find_elements.side_effect = [[], [title, self.button]] * 4
            with self.assertRaises(TimeoutException):
                actions.tap_install_ventoy(self.driver)
        self.driver.find_elements.side_effect = None
        self.button.click.assert_not_called()
        for button in (
            _fake_element(resource_id="android:id/aerr_close", text="Close app"),
            _fake_element(resource_id="android:id/aerr_wait", text="Wait", enabled="false"),
            _fake_element(resource_id="android:id/aerr_wait", text="Wait", displayed=False),
        ):
            self.driver.find_elements.return_value = [self.title, button]
            self.assertIsNone(actions._bliss_wait_button(self.driver))
        for resource in ("parentPanel", "alertTitle", "aerr_wait", "aerr_close"):
            self.assertIn(f'@package="android" and @resource-id="android:id/{resource}"', actions._BLISS_ANR_CONTROLS)
        self.warning.assert_not_called()

    def test_no_dialog_probe_on_normal_or_non_ci_scans(self):
        self.driver.find_elements.return_value = [Mock()]
        actions.tap_install_ventoy(self.driver)
        self.driver.find_elements.assert_called_once_with("xpath", '//*[@resource-id="installVentoyCTA"]')
        self.driver.find_elements.reset_mock()
        self.driver.find_elements.return_value = []
        with patch.dict(os.environ, GITHUB_ACTIONS=""), self.assertRaises(TimeoutException):
            actions.tap_install_ventoy(self.driver)
        query = call("xpath", '//*[@resource-id="installVentoyCTA"]')
        self.assertEqual(self.driver.find_elements.call_args_list, [query] * 4)


class PermissionTrace:
    def __init__(self, frames, *, granted_resource_id=""):
        self.frames = frames
        self.frame = (False, False)
        self.granted = _fake_element(resource_id=granted_resource_id, content_desc="Permission granted")
        self.ok = _fake_element(resource_id="android:id/button1", enabled="true")
        self.confirmation = Mock()
        self.confirmation.is_displayed.return_value = True
        self.confirmation.get_attribute.side_effect = (
            lambda attribute: "writeImageButton" if attribute == "resource-id" else self.frame[2]
        )
        self.install_selector = _fake_element(resource_id="ventoyInstallPartitionStyleButton")
        self.queries = []

    def find_elements(self, by, value):
        self.queries.append(value)
        if value != actions._USB_PERMISSION_STATE_XPATH:
            raise AssertionError(f"Unexpected USB permission XPath: {value}")
        found = []
        if self.frame[0]:
            found.append(self.granted)
        if len(self.frame) > 2:
            found.append(self.confirmation)
        if len(self.frame) > 3 and self.frame[3]:
            found.append(self.install_selector)
        if self.frame[1]:
            found.append(self.ok)
        return found

    def until(self, predicate):
        for frame in self.frames:
            self.frame = frame
            if predicate(self):
                return True
        raise TimeoutException("Permission was never confirmed")


class DeviceSelectionTrace:
    def __init__(self, frames):
        self.frames = frames
        self.frame = None
        self.row = _fake_element(resource_id="usbDeviceListItem", enabled="true")
        self.confirmation = _fake_element(resource_id="writeImageButton", enabled="true")
        self.queries = []

    def find_elements(self, by, value):
        self.queries.append(value)
        if value == actions._USB_SELECTION_XPATH:
            if self.frame == "picker":
                return [self.row]
            if self.frame == "confirmation":
                return [self.confirmation]
            if self.frame == "both":
                return [self.row, self.confirmation]
            return []
        if value == '//*[@resource-id="writeImageButton"]':
            return [self.confirmation] if self.frame in ("confirmation", "both") else []
        raise AssertionError("Device selection must use actionable tags, not decorative descriptions")

    def until(self, predicate):
        for frame in self.frames:
            self.frame = frame
            if predicate(self):
                return True
        raise TimeoutException("USB selection never reached confirmation")


class UsbDeviceSelectionTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, VENDROID_TEST_USB_BUS=""))

    def select(self, trace):
        with patch.object(actions, "get_wait", return_value=trace) as wait:
            actions.select_first_usb_device_if_multiple(trace)
        wait.assert_called_once_with(trace, 15)

    def test_delayed_row_without_a_decorative_icon_reaches_confirmation(self):
        # Real CI stayed on the one-device sheet after its decorative USB icon
        # lost its content description. Delayed UI must not be skipped either.
        trace = DeviceSelectionTrace(["waiting", "picker", "picker", "confirmation"])
        self.select(trace)
        trace.row.click.assert_called_once()
        self.assertEqual(trace.frame, "confirmation")
        self.assertEqual(trace.queries, [
            actions._USB_SELECTION_XPATH,
            actions._USB_SELECTION_XPATH,
            '//*[@resource-id="writeImageButton"]',
            '//*[@resource-id="writeImageButton"]',
        ])

    def test_an_already_selected_device_needs_no_picker_click(self):
        trace = DeviceSelectionTrace(["confirmation"])
        self.select(trace)
        trace.row.click.assert_not_called()
        self.assertEqual(trace.queries, [actions._USB_SELECTION_XPATH])

    def test_confirmation_takes_precedence_over_a_visible_picker_row(self):
        trace = DeviceSelectionTrace(["both"])
        self.select(trace)
        trace.row.click.assert_not_called()

    def test_missing_picker_and_confirmation_is_a_failure(self):
        trace = DeviceSelectionTrace(["waiting", "waiting"])
        with self.assertRaises(TimeoutException):
            self.select(trace)
        trace.row.click.assert_not_called()
        self.assertEqual(len(trace.queries), 2)

    def test_hidden_or_disabled_rows_do_not_select_a_device(self):
        for displayed, enabled in ((False, "true"), (True, "false")):
            with self.subTest(displayed=displayed, enabled=enabled):
                trace = DeviceSelectionTrace(["picker"])
                trace.row = _fake_element(resource_id="usbDeviceListItem", enabled=enabled, displayed=displayed)
                with self.assertRaises(TimeoutException):
                    self.select(trace)
                trace.row.click.assert_not_called()


class UsbPermissionTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, VENDROID_TEST_USB_BUS=""))

    def grant(self, trace):
        button = Mock()
        with patch.object(actions, "wait_for_scan_element", return_value=button), \
                patch.object(actions, "get_wait", return_value=trace) as wait:
            actions.grant_usb_permission(trace)
        wait.assert_called_once_with(trace, 15)
        button.click.assert_called_once()

    def test_delayed_dialog_is_accepted_before_the_grant_returns(self):
        trace = PermissionTrace([(False, False), (False, False), (False, True), (True, False)])
        self.grant(trace)
        trace.ok.click.assert_called_once()
        self.assertTrue(trace.frame[0])
        self.assertEqual(len(trace.queries), 4)

    def test_existing_permission_needs_no_system_dialog(self):
        trace = PermissionTrace([(True, False)])
        self.grant(trace)
        trace.ok.click.assert_not_called()

    def test_merged_grant_button_with_permission_granted_desc_confirms_grant(self):
        trace = PermissionTrace([(True, False, "false")], granted_resource_id="grantUsbPermissionButton")
        self.grant(trace)
        trace.ok.click.assert_not_called()

    def test_missing_dialog_and_permission_is_a_failure(self):
        trace = PermissionTrace([(False, False), (False, False)])
        with self.assertRaises(TimeoutException):
            self.grant(trace)

    def test_accepting_a_dialog_without_a_grant_is_a_failure(self):
        trace = PermissionTrace([(False, True), (False, False)])
        with self.assertRaises(TimeoutException):
            self.grant(trace)
        trace.ok.click.assert_called_once()

    def test_disabled_system_dialog_ok_button_is_not_clicked(self):
        trace = PermissionTrace([(False, True), (False, False)])
        trace.ok = _fake_element(resource_id="android:id/button1", enabled="false")
        with self.assertRaises(TimeoutException):
            self.grant(trace)
        trace.ok.click.assert_not_called()

    def test_ready_action_confirms_grant_when_ready_card_hides_the_checkmark(self):
        # Real CI showed the footer enabled after the grant while the taller
        # ready card moved the checkmark out of the accessibility viewport.
        trace = PermissionTrace([
            (False, False, "false"), (False, True, "false"), (False, False, "true"),
        ])
        self.grant(trace)
        trace.ok.click.assert_called_once()
        self.assertFalse(trace.frame[0])
        self.assertEqual(len(trace.queries), 3)

    def test_ready_action_can_confirm_existing_permission_without_a_dialog(self):
        trace = PermissionTrace([(False, False, "true")])
        self.grant(trace)
        trace.ok.click.assert_not_called()

    def test_a_disabled_action_and_no_checkmark_do_not_confirm_permission(self):
        trace = PermissionTrace([(False, False, "false")])
        with self.assertRaises(TimeoutException):
            self.grant(trace)

    def test_an_enabled_but_hidden_action_does_not_confirm_permission(self):
        trace = PermissionTrace([(False, False, "true")])
        trace.confirmation.is_displayed.return_value = False
        with self.assertRaises(TimeoutException):
            self.grant(trace)

    def test_accepting_dialog_with_a_disabled_action_is_still_unconfirmed(self):
        trace = PermissionTrace([(False, True, "false"), (False, False, "false")])
        with self.assertRaises(TimeoutException):
            self.grant(trace)
        trace.ok.click.assert_called_once()

    def test_capacity_blocked_action_can_still_complete_with_visible_checkmark(self):
        trace = PermissionTrace([(True, False, "false")])
        self.grant(trace)
        trace.ok.click.assert_not_called()

    def test_completed_scan_confirms_grant_when_capacity_blocks_the_action(self):
        # The real 3 TiB trace had a completed scan, hidden grant checkmark,
        # and a disabled Install footer until GPT was selected.
        trace = PermissionTrace([(False, False, "false", True)])
        self.grant(trace)
        trace.ok.click.assert_not_called()

    def test_completed_scan_waits_for_a_delayed_permission_dialog(self):
        trace = PermissionTrace([
            (False, False, "false", False), (False, True, "false", False),
            (False, False, "false", True),
        ])
        self.grant(trace)
        trace.ok.click.assert_called_once()
        self.assertTrue(trace.frame[3])

    def test_a_hidden_install_selector_does_not_confirm_permission(self):
        trace = PermissionTrace([(False, False, "false", True)])
        trace.install_selector.is_displayed.return_value = False
        with self.assertRaises(TimeoutException):
            self.grant(trace)

    def test_denied_access_without_a_completed_scan_is_still_unconfirmed(self):
        trace = PermissionTrace([
            (False, True, "false", False), (False, False, "false", False),
        ])
        with self.assertRaises(TimeoutException):
            self.grant(trace)
        trace.ok.click.assert_called_once()

    def test_post_scan_xpath_covers_recognized_ventoy_controls(self):
        for tag in (
            "ventoyInstallPartitionStyleButton",
            "ventoySecureBootStatus",
            "ventoyClearButton",
            "ventoyRequiresPreview",
        ):
            self.assertIn(f'@resource-id="{tag}"', actions._USB_PERMISSION_STATE_XPATH)
        self.assertIn(actions._PERMISSION_DIALOG_OK_PREDICATE, actions._USB_PERMISSION_STATE_XPATH)

    def test_get_wait_retries_when_recomposition_invalidates_a_permission_element(self):
        stale = Mock()
        stale.is_displayed.side_effect = StaleElementReferenceException("stale during recomposition")
        ready = _fake_element(resource_id="ventoyInstallPartitionStyleButton")
        polls = [0]

        class FlakyDriver:
            def find_elements(self, by, value):
                if value != actions._USB_PERMISSION_STATE_XPATH:
                    raise AssertionError(f"Unexpected USB permission XPath: {value}")
                polls[0] += 1
                return [stale] if polls[0] == 1 else [ready]

        with patch.object(actions, "wait_for_scan_element"):
            actions.grant_usb_permission(FlakyDriver())
        self.assertEqual(polls[0], 2)


class WaitPollingTest(unittest.TestCase):
    def test_default_control_deadline_allows_a_second_lookup_after_a_slow_frame(self):
        driver = Mock()
        clock = [0.0]
        button = Mock()

        def lookup(**kwargs):
            if not clock[0]:
                clock[0] += 4.2
                raise StaleElementReferenceException("stalled during recomposition")
            return button

        driver.find_element.side_effect = lookup
        with (patch.object(utils.time, "monotonic", side_effect=lambda: clock[0]),
              patch.object(utils.time, "sleep") as pause):
            self.assertIs(utils.wait_for_element(driver, '//*[@resource-id="writeImageButton"]'), button)
        self.assertEqual(driver.find_element.call_count, 2)
        pause.assert_called_once_with(0.5)
        self.assertEqual(utils.get_wait(driver)._timeout, 15)

    def test_wait_for_success_uses_strict_textview_xpath_and_two_second_polling(self):
        driver = Mock()
        with patch.object(actions, "wait_for_element") as wait:
            actions.wait_for_success(driver, timeout=240)
        wait.assert_called_once_with(
            driver,
            '//android.widget.TextView[@resource-id="success_write_title"]',
            timeout=240,
            poll_frequency=2.0,
        )

    def test_get_wait_and_wait_for_element_propagate_poll_frequency_and_preserve_default(self):
        driver = Mock()
        element = Mock()
        driver.find_element.return_value = element

        default_wait = utils.get_wait(driver)
        self.assertEqual(default_wait._poll, 0.5)

        slow_wait = utils.get_wait(driver, timeout=240, poll_frequency=2.0)
        self.assertEqual(slow_wait._poll, 2.0)

        with patch.object(utils, "get_wait", wraps=utils.get_wait) as get_wait:
            found = utils.wait_for_element(
                driver,
                '//android.widget.TextView[@resource-id="success_write_title"]',
                timeout=120,
                poll_frequency=2.0,
            )
        self.assertIs(found, element)
        get_wait.assert_called_once_with(driver, 120, poll_frequency=2.0)
        driver.find_element.assert_called_once_with(
            by=utils.AppiumBy.XPATH,
            value='//android.widget.TextView[@resource-id="success_write_title"]',
        )


if __name__ == "__main__":
    unittest.main()
