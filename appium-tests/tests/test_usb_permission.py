"""Replay Appium setup, confirmation scrolling and delayed USB dialogs."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from selenium.common import StaleElementReferenceException, TimeoutException
from selenium.common.exceptions import WebDriverException

from vendroid import actions, utils


class AndroidSessionTest(unittest.TestCase):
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


class PermissionTrace:
    def __init__(self, frames):
        self.frames = frames
        self.frame = (False, False)
        self.granted = Mock()
        self.granted.is_displayed.return_value = True
        self.ok = Mock()
        self.ok.is_displayed.return_value = True
        self.ok.get_attribute.return_value = "true"
        self.confirmation = Mock()
        self.confirmation.is_displayed.return_value = True
        self.confirmation.get_attribute.side_effect = lambda attribute: self.frame[2]
        self.install_selector = Mock()
        self.install_selector.is_displayed.return_value = True

    def find_elements(self, by, value):
        if value == '//*[@content-desc="Permission granted"]':
            return [self.granted] if self.frame[0] else []
        if value == '//*[@resource-id="writeImageButton"]':
            return [self.confirmation] if len(self.frame) > 2 else []
        if value == actions._POST_SCAN_CONTROL_XPATH:
            return [self.install_selector] if len(self.frame) > 3 and self.frame[3] else []
        if value == '//*[@package="com.android.systemui" and @resource-id="android:id/button1" and @text="OK"]':
            return [self.ok] if self.frame[1] else []
        raise AssertionError(f"Unexpected USB permission XPath: {value}")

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
        self.row = Mock()
        self.row.is_displayed.return_value = True
        self.row.get_attribute.return_value = "true"
        self.confirmation = Mock()
        self.confirmation.is_displayed.return_value = True
        self.queries = []

    def find_elements(self, by, value):
        self.queries.append(value)
        if value == '//*[@resource-id="usbDeviceListItem"]':
            return [self.row] if self.frame == "picker" else []
        if value == '//*[@resource-id="writeImageButton"]':
            return [self.confirmation] if self.frame == "confirmation" else []
        raise AssertionError("Device selection must use actionable tags, not decorative descriptions")

    def until(self, predicate):
        for frame in self.frames:
            self.frame = frame
            if predicate(self):
                return True
        raise TimeoutException("USB selection never reached confirmation")


class UsbDeviceSelectionTest(unittest.TestCase):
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

    def test_an_already_selected_device_needs_no_picker_click(self):
        trace = DeviceSelectionTrace(["confirmation"])
        self.select(trace)
        trace.row.click.assert_not_called()

    def test_missing_picker_and_confirmation_is_a_failure(self):
        trace = DeviceSelectionTrace(["waiting", "waiting"])
        with self.assertRaises(TimeoutException):
            self.select(trace)
        trace.row.click.assert_not_called()

    def test_hidden_or_disabled_rows_do_not_select_a_device(self):
        for displayed, enabled in ((False, "true"), (True, "false")):
            with self.subTest(displayed=displayed, enabled=enabled):
                trace = DeviceSelectionTrace(["picker"])
                trace.row.is_displayed.return_value = displayed
                trace.row.get_attribute.return_value = enabled
                with self.assertRaises(TimeoutException):
                    self.select(trace)
                trace.row.click.assert_not_called()


class UsbPermissionTest(unittest.TestCase):
    def grant(self, trace):
        button = Mock()
        with patch.object(actions, "wait_for_element", return_value=button), \
                patch.object(actions, "get_wait", return_value=trace) as wait:
            actions.grant_usb_permission(trace)
        wait.assert_called_once_with(trace, 15)
        button.click.assert_called_once()

    def test_delayed_dialog_is_accepted_before_the_grant_returns(self):
        trace = PermissionTrace([(False, False), (False, False), (False, True), (True, False)])
        self.grant(trace)
        trace.ok.click.assert_called_once()
        self.assertTrue(trace.frame[0])

    def test_existing_permission_needs_no_system_dialog(self):
        trace = PermissionTrace([(True, False)])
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

    def test_ready_action_confirms_grant_when_ready_card_hides_the_checkmark(self):
        # Real CI showed the footer enabled after the grant while the taller
        # ready card moved the checkmark out of the accessibility viewport.
        trace = PermissionTrace([
            (False, False, "false"), (False, True, "false"), (False, False, "true"),
        ])
        self.grant(trace)
        trace.ok.click.assert_called_once()
        self.assertFalse(trace.frame[0])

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
            self.assertIn(f'@resource-id="{tag}"', actions._POST_SCAN_CONTROL_XPATH)

    def test_get_wait_retries_when_recomposition_invalidates_a_permission_element(self):
        stale = Mock()
        stale.is_displayed.side_effect = StaleElementReferenceException("stale during recomposition")
        ready = Mock()
        ready.is_displayed.return_value = True
        polls = [0]

        class FlakyDriver:
            def find_elements(self, by, value):
                if value == '//*[@content-desc="Permission granted"]':
                    polls[0] += 1
                    return [stale] if polls[0] == 1 else []
                if value == actions._POST_SCAN_CONTROL_XPATH:
                    return [ready]
                return []

        result = utils.get_wait(FlakyDriver(), timeout=2).until(actions._complete_usb_permission)
        self.assertTrue(result)
        self.assertEqual(polls[0], 2)


if __name__ == "__main__":
    unittest.main()
