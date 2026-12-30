import os

from appium.webdriver import Remote
from selenium.webdriver.support.ui import WebDriverWait

from vendroid.utils import CONTROL_TIMEOUT_SECONDS, get_wait, wait_for_element


_BLISS_ANR_CONTROLS = (
    '//*[@package="android" and @resource-id="android:id/parentPanel"'
    ' and .//*[@package="android" and @resource-id="android:id/alertTitle"]'
    ' and .//*[@package="android" and @resource-id="android:id/aerr_wait"]'
    ' and .//*[@package="android" and @resource-id="android:id/aerr_close"]]'
    '//*[@package="android" and (@resource-id="android:id/alertTitle" or @resource-id="android:id/aerr_wait")]'
)


def _bliss_wait_button(driver: Remote):
    # In runs 52654861557 and 52654865742 a gesture monitor timed out.
    # The system alert stayed on top of the USB prompt or the home screen.
    controls = driver.find_elements("xpath", _BLISS_ANR_CONTROLS)
    if len(controls) != 2:
        return None
    title, button = controls
    label = title.get_attribute("text")
    if (title.get_attribute("resource-id") == "android:id/alertTitle" and title.is_displayed()
            and label in ("Launcher3 isn't responding", "System UI isn't responding")
            and button.get_attribute("resource-id") == "android:id/aerr_wait"
            and button.get_attribute("text") == "Wait" and button.is_displayed() and button.is_enabled()):
        print(f'::warning::Bliss reported "{label}". Selecting Wait once within the original USB test timeout.')
        return button
    return None


def _scan_lookup(driver: Remote):
    """Share one system Wait allowance between polls for the same control."""
    can_wait = os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("VENDROID_TEST_USB_BUS") in ("xhci.0", "uhci.0")

    def find(xpath: str):
        nonlocal can_wait
        elements = driver.find_elements("xpath", xpath)
        if not elements and can_wait and (button := _bliss_wait_button(driver)):
            # Consume the allowance before clicking, even if the element goes stale.
            can_wait = False
            button.click()
        return elements

    return find


def wait_for_scan_element(driver: Remote, xpath: str):
    find = _scan_lookup(driver)
    return get_wait(driver, CONTROL_TIMEOUT_SECONDS).until(lambda _: find(xpath))[0]


def tap_install_ventoy(driver: Remote):
    wait_for_scan_element(driver, '//*[@resource-id="installVentoyCTA"]').click()


def open_ventoy_advanced_options(driver: Remote):
    button = wait_for_element(driver, '//*[@resource-id="ventoyAdvancedOptionsButton"]', timeout=30)
    button.click()


def reveal_confirmation_control(driver: Remote, tag: str, *, direction: str):
    """Scroll the confirmation content, leaving its fixed warning and actions in place."""
    target = f'//*[@resource-id="{tag}"]'

    def visible(current):
        return next((row for row in current.find_elements("xpath", target) if row.is_displayed()), None)

    # UiScrollable can report no match after a successful swipe in Compose.
    # Re-read the actual control after every gesture, even at the end of the list.
    for _ in range(4):
        if control := visible(driver):
            return control
        content = wait_for_element(driver, '//*[@scrollable="true"]')
        more = driver.execute_script(
            "mobile: scrollGesture", {"elementId": content.id, "direction": direction, "percent": 0.65},
        )
        if not more:
            break
    return get_wait(driver, 10).until(visible, message=f"{tag} did not appear after scrolling {direction}")


def assert_mirror_controls_without_age(driver: Remote):
    wait_for_element(driver, '//*[@resource-id="ventoyOnlineUpdateButton"]', timeout=30)
    disclosure = wait_for_element(driver, '//*[@resource-id="ventoyMirrorDisclosure"]', timeout=15)
    assert "Vendroid" in disclosure.get_attribute("text")
    assert not driver.find_elements(
        "xpath", '//*[@resource-id="onlineBirthDay" or @resource-id="onlineBirthMonth" '
        'or @resource-id="onlineBirthYear" or @resource-id="onlineAccessRestricted"]',
    ), "Optional mirror downloads must not require an age entry"


def _scroll_advanced_options_to(driver: Remote, resource_id: str):
    # Compose omits sheet rows below the viewport from the accessibility tree. Only scroll
    # forward: UiScrollable first swipes down to the beginning, which dismisses a modal sheet.
    target = f'//*[@resource-id="{resource_id}"]'
    for _ in range(8):
        if any(element.is_displayed() for element in driver.find_elements("xpath", target)):
            return
        sheet = wait_for_element(driver, '//*[@resource-id="ventoyAdvancedOptionsSheet"]')
        can_scroll_more = driver.execute_script(
            "mobile: scrollGesture", {"elementId": sheet.id, "direction": "down", "percent": 0.5},
        )
        if not can_scroll_more:
            return


def configure_ventoy_options(
    driver: Remote,
    label: str,
    reserved_mib: int,
    cluster_size: str,
    partition_style: str | None = None,
    small_usb_transfers: bool = False,
    secure_boot: bool | None = None,
):
    if partition_style is not None:
        partition_button = wait_for_element(driver, '//*[@resource-id="ventoyPartitionStyleButton"]')
        partition_button.click()
        wait_for_element(driver, f'//*[@text="{partition_style}"]').click()

    label_field = wait_for_element(driver, '//*[@resource-id="ventoyVolumeLabelField"]')
    driver.execute_script("mobile: replaceElementValue", {"elementId": label_field.id, "text": label})
    WebDriverWait(driver, 5).until(lambda _: label_field.get_attribute("text") == label)

    cluster_button = wait_for_element(driver, '//*[@resource-id="ventoyClusterSizeButton"]')
    cluster_button.click()
    wait_for_element(driver, f'//*[@text="{cluster_size}"]').click()

    reserve_switch = wait_for_element(driver, '//*[@resource-id="ventoyReserveSpaceSwitch"]')
    if reserve_switch.get_attribute("checked") != "true":
        reserve_switch.click()
    reserve_field = wait_for_element(driver, '//*[@resource-id="ventoyReservedSpaceField"]')
    driver.execute_script(
        "mobile: replaceElementValue", {"elementId": reserve_field.id, "text": str(reserved_mib)}
    )
    WebDriverWait(driver, 5).until(lambda _: reserve_field.get_attribute("text") == str(reserved_mib))

    if secure_boot is not None:
        _scroll_advanced_options_to(driver, "ventoySecureBootSwitch")
        sb_switch = wait_for_element(driver, '//*[@resource-id="ventoySecureBootSwitch"]')
        if (sb_switch.get_attribute("checked") == "true") != secure_boot:
            sb_switch.click()
        WebDriverWait(driver, 5).until(
            lambda _: (sb_switch.get_attribute("checked") == "true") == secure_boot
        )
    _scroll_advanced_options_to(driver, "ventoySmallUsbTransfersSwitch")
    transfers_switch = wait_for_element(driver, '//*[@resource-id="ventoySmallUsbTransfersSwitch"]')
    if (transfers_switch.get_attribute("checked") == "true") != small_usb_transfers:
        transfers_switch.click()
    WebDriverWait(driver, 5).until(
        lambda _: (transfers_switch.get_attribute("checked") == "true") == small_usb_transfers
    )
    _scroll_advanced_options_to(driver, "ventoyApplyOptionsButton")
    wait_for_element(driver, '//*[@resource-id="ventoyApplyOptionsButton"]').click()
    summary = wait_for_element(driver, '//*[@resource-id="ventoyOptionsSummary"]', timeout=15)
    WebDriverWait(driver, 5).until(
        lambda _: ("Smaller USB transfers" in summary.get_attribute("text")) == small_usb_transfers
    )
    if secure_boot is not None:
        WebDriverWait(driver, 5).until(
            lambda _: ("Secure Boot off" in summary.get_attribute("text")) == (not secure_boot)
        )


def assert_secure_boot_toggle_locked(driver: Remote):
    _scroll_advanced_options_to(driver, "ventoySecureBootSwitch")
    sb_switch = wait_for_element(driver, '//*[@resource-id="ventoySecureBootSwitch"]')
    assert sb_switch.get_attribute("checked") == "true", "Secure Boot must default to enabled"
    assert sb_switch.get_attribute("enabled") == "false", "Secure Boot toggle must stay locked outside Preview"


_USB_SELECTION_XPATH = '//*[@resource-id="writeImageButton" or @resource-id="usbDeviceListItem"]'


def select_first_usb_device_if_multiple(driver: Remote, timeout: int = 15):
    selected = False
    find = _scan_lookup(driver)

    def select_or_confirm(_):
        nonlocal selected
        if selected:
            return any(
                element.is_displayed()
                for element in find('//*[@resource-id="writeImageButton"]')
            )
        rows = []
        for element in find(_USB_SELECTION_XPATH):
            if not element.is_displayed():
                continue
            resource_id = element.get_attribute("resource-id")
            if resource_id == "writeImageButton":
                return True
            if resource_id == "usbDeviceListItem":
                rows.append(element)
        for row in rows:
            if row.get_attribute("enabled") == "true":
                row.click()
                selected = True
                break
        return False

    get_wait(driver, timeout).until(select_or_confirm)


def grant_usb_permission(driver: Remote):
    wait_for_scan_element(driver, '//*[@resource-id="grantUsbPermissionButton"]').click()

    # A delayed system dialog must not be mistaken for an existing grant.
    find = _scan_lookup(driver)
    get_wait(driver, 15).until(lambda _: _complete_usb_permission(find(_USB_PERMISSION_STATE_XPATH)))


_POST_SCAN_CONTROL_TAGS = (
    "ventoyInstallPartitionStyleButton",
    "ventoySecureBootStatus",
    "ventoyClearButton",
    "ventoyRequiresPreview",
)
_PERMISSION_DIALOG_OK_PREDICATE = (
    '@package="com.android.systemui" and @resource-id="android:id/button1" and @text="OK"'
)
# Combine grant confirmation, enabled footer, post-scan controls, and the system
# dialog into one accessibility tree query per poll.
_USB_PERMISSION_STATE_XPATH = (
    '//*[@content-desc="Permission granted" '
    'or @resource-id="writeImageButton" '
    + "".join(f'or @resource-id="{tag}" ' for tag in _POST_SCAN_CONTROL_TAGS)
    + f'or ({_PERMISSION_DIALOG_OK_PREDICATE})]'
)


def _complete_usb_permission(elements) -> bool:
    dialog_buttons = []
    for element in elements:
        if not element.is_displayed():
            continue
        resource_id = element.get_attribute("resource-id")
        # Post-scan controls appear only after a permission-backed USB scan succeeds,
        # covering large drives and newer Ventoy installs where the footer stays disabled
        # or the grant checkmark scrolls out of the accessibility viewport.
        if resource_id in _POST_SCAN_CONTROL_TAGS:
            return True
        # The ready card can move the grant checkmark below the scroll viewport.
        # This fixed footer action also requires hasUsbPermission in the app.
        if resource_id == "writeImageButton":
            if element.get_attribute("enabled") == "true":
                return True
            continue
        if resource_id == "android:id/button1":
            dialog_buttons.append(element)
            continue
        if element.get_attribute("content-desc") == "Permission granted":
            return True
    for button in dialog_buttons:
        if button.get_attribute("enabled") == "true":
            button.click()
            break
    return False


def confirm_write_image(driver: Remote):
    write_image_btn = wait_for_element(driver, '//*[@resource-id="writeImageButton"]')
    assert write_image_btn.is_displayed(), "Confirmation action must remain visible"
    write_image_btn.click()


def confirm_lay_flat_sheet(driver: Remote):
    """The Bliss guest has no gravity sensor. Every write requires an explicit Continue."""
    find = _scan_lookup(driver)

    def ready(_):
        controls = find(
            '//android.widget.TextView[@resource-id="layFlatExplanation" or @resource-id="layFlatSkipButton"]'
        )
        if len(controls) != 2:
            return False
        visible = {row.get_attribute("resource-id"): row for row in controls if row.is_displayed()}
        explanation, button = visible.get("layFlatExplanation"), visible.get("layFlatSkipButton")
        if not explanation or not button or not button.is_enabled():
            return False
        assert "disconnect the drive" in explanation.get_attribute("text"), "Lay-flat sheet must say why"
        return button

    # Never retry a click that might have started a write.
    button = get_wait(driver, CONTROL_TIMEOUT_SECONDS).until(
        ready, message="Missing lay-flat explanation or Continue button",
    )
    button.click()


SUCCESS_POLL_SECONDS = 2.0


def wait_for_success(driver: Remote, timeout: int = 120):
    wait_for_element(
        driver,
        '//android.widget.TextView[@resource-id="success_write_title"]',
        timeout=timeout,
        poll_frequency=SUCCESS_POLL_SECONDS,
    )
