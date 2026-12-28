from datetime import datetime, timezone

import pytest
from playwright.sync_api import Error, sync_playwright

from sever.upload_queue.facebook_uploader import FacebookManifestUploader


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Error as exc:
            pytest.skip(f"Chromium unavailable: {exc}")
        yield browser
        browser.close()


@pytest.fixture
def composer(browser, tmp_path, monkeypatch):
    import sever.upload_queue.facebook_uploader as module

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 18, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(module, "datetime", FrozenDateTime)
    page = browser.new_page()
    page.set_content('''
        <button aria-pressed="false">Schedule</button>
        <input id="date" placeholder="dd/mm/yyyy" value="1 Tháng 12, 2026" readonly>
        <input aria-label="hour" value="00"><input aria-label="minute" value="00">
        <section id="calendar" hidden>
          <div role="heading" id="month">Tháng 12, 2026</div>
          <button aria-label="Tháng tới" id="next"></button>
          <div role="grid" id="grid">CN T2</div>
        </section>
        <script>
          const date = document.querySelector('#date');
          const cal = document.querySelector('#calendar');
          const grid = document.querySelector('#grid');
          const month = document.querySelector('#month');
          date.onclick = () => cal.hidden = false;
          window.clickedDates = [];
          function draw(iso, value) {
            grid.innerHTML = 'CN T2' + '<span role="button">2</span>'.repeat(31);
            function day(dayIso, dayValue) {
              const button = document.createElement('button');
              button.setAttribute('role', 'button');
              button.dataset.date = dayIso;
              button.innerText = '1';
              button.onclick = () => {
                window.clickedDates.push(dayIso);
                date.value = dayValue;
                cal.hidden = true;
              };
              grid.prepend(button);
            }
            day(iso, value);
            if (iso === '2027-01-01') day('2026-12-01', '1 Tháng 12, 2026');
          }
          draw('2026-12-01', '1 Tháng 12, 2026');
          document.querySelector('#next').onclick = () => setTimeout(() => {
            month.innerText = 'January 2027';
            draw('2027-01-01', '1 Tháng 1, 2027');
          }, 75);
        </script>
    ''')
    uploader = FacebookManifestUploader(str(tmp_path))
    uploader._page = page
    yield uploader, page
    page.close()


def test_schedule_awaits_new_month_and_selects_exact_day(composer):
    uploader, page = composer
    assert uploader._set_schedule("2027-01-01T10:05:00+07:00")
    assert page.evaluate("window.clickedDates") == ["2027-01-01"]
    assert page.locator('[aria-label="hour"]').input_value() == "10"
    assert page.locator('[aria-label="minute"]').input_value() == "05"


def test_lost_submit_response_does_not_try_another_click(monkeypatch, tmp_path):
    from unittest.mock import Mock

    uploader = FacebookManifestUploader(str(tmp_path))
    page = Mock()
    uploader._page = page
    uploader._dismiss_all_popups = Mock()
    uploader._assert_target_page_active = Mock()
    fallback = Mock()
    page.locator.return_value.all.return_value = [fallback]
    fallback.is_visible.return_value = True
    fallback.bounding_box.return_value = {"y": 500}
    page.evaluate.side_effect = RuntimeError("response lost after submit click")

    with pytest.raises(RuntimeError, match="outcome unconfirmed"):
        uploader._step_publish_confirm("channel")
    fallback.click.assert_not_called()
    assert uploader._publish_clicked_for_current_upload


@pytest.mark.parametrize("mismatch", ["date", "hour", "minute", "unreadable"])
def test_pre_submit_rejects_mismatched_schedule_without_clicking(composer, monkeypatch, mismatch):
    uploader, page = composer
    page.locator('[aria-label="hour"]').fill("10" if mismatch != "hour" else "11")
    page.locator('[aria-label="minute"]').fill("05" if mismatch != "minute" else "06")
    if mismatch == "unreadable":
        page.locator("#date").evaluate("input => input.value = 'unknown'")
    target = "2027-01-01T10:05:00+07:00"
    if mismatch == "date":
        page.locator("#date").evaluate("input => input.value = '1 Tháng 2, 2027'")
    if mismatch in {"hour", "minute"}:
        page.locator("#date").evaluate("input => input.value = '1 Tháng 1, 2027'")
    monkeypatch.setattr(uploader, "_assert_target_page_active", lambda *a, **kw: None)
    monkeypatch.setattr(uploader, "_click_blue_publish_button", lambda: pytest.fail("clicked before schedule verification"))
    with pytest.raises(RuntimeError, match="configure Facebook schedule"):
        uploader._step_publish_confirm("channel", privacy="schedule", scheduled_time=target)
    assert page.evaluate("window.clickedDates") == []


def test_out_of_range_month_is_not_clicked(composer):
    uploader, page = composer
    assert not uploader._set_schedule("2028-02-01T10:05:00+07:00")
    assert page.evaluate("window.clickedDates") == []


def test_schedule_types_into_masked_time_spinbuttons(composer):
    uploader, page = composer
    page.evaluate("""() => {
      for (const label of ['hour', 'minute']) {
        const el = document.querySelector(`[aria-label="${label}"]`);
        let typed = false;
        el.value = '';
        el.addEventListener('keydown', (e) => { if (/^[0-9]$/.test(e.key)) typed = true; });
        el.addEventListener('input', () => { if (!typed) el.value = ''; });
      }
    }""")
    assert uploader._set_schedule("2027-01-01T10:05:00+07:00")
    assert page.locator('[aria-label="hour"]').input_value() == "10"
    assert page.locator('[aria-label="minute"]').input_value() == "05"


def test_schedule_finds_nav_button_outside_heading_wrapper(composer):
    uploader, page = composer
    page.evaluate("""() => {
      const cal = document.querySelector('#calendar');
      const next = document.querySelector('#next');
      const navBar = document.createElement('div');
      navBar.appendChild(next);
      const inner = document.createElement('div');
      inner.appendChild(document.querySelector('#month'));
      inner.appendChild(document.querySelector('#grid'));
      cal.appendChild(navBar);
      cal.appendChild(inner);
    }""")
    assert uploader._set_schedule("2027-01-01T10:05:00+07:00")
    assert page.evaluate("window.clickedDates") == ["2027-01-01"]


def test_schedule_ignores_non_calendar_visible_grids(composer):
    uploader, page = composer
    page.evaluate("""() => {
      document.querySelector('#next').setAttribute('aria-label', 'Tháng tới, tháng 1');
      for (const name of ['Feed', 'Sidebar', 'Preview']) {
        const box = document.createElement('section');
        box.innerHTML = `<div role="heading">${name}</div><div role="grid">row</div>`;
        document.body.prepend(box);
      }
    }""")
    assert uploader._set_schedule("2027-01-01T10:05:00+07:00")
    assert page.evaluate("window.clickedDates") == ["2027-01-01"]
    assert page.locator('[aria-label="hour"]').input_value() == "10"
    assert page.locator('[aria-label="minute"]').input_value() == "05"
