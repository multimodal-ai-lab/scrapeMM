"""Offline: Telegram's public web widget, which serves the posts the bot cannot read
(public groups') and channel pages (t.me/s/channel?before=N)."""
from scrapemm.server.integrations.firecrawl.firecrawl import _NEEDED_TIMEOUT
from scrapemm.server.integrations.telegram import _widget_posts

WIDGET = """
<div class="tgme_widget_message text_not_supported_wrap service_message js-widget_message"
     data-post="chan/1"><div class="tgme_widget_message_bubble">Channel created</div></div>
<div class="tgme_widget_message js-widget_message" data-post="chan/2">
  <div class="tgme_widget_message_bubble">
    <div class="tgme_widget_message_forwarded_from">Forwarded from
      <a class="tgme_widget_message_forwarded_from_name" href="https://t.me/other/5"><span>Other</span></a></div>
    <a class="tgme_widget_message_owner_name"><span>Chan</span></a>
    <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn4.telesco.pe/file/a.jpg')"></a>
    <video src="https://cdn4.telesco.pe/file/b.mp4" class="tgme_widget_message_video js-message_video"></video>
    <div class="tgme_widget_message_text js-message_text"><div class="tgme_widget_message_text js-message_text">Hello</div></div>
    <span class="tgme_widget_message_views">1.2K</span>
    <a class="tgme_widget_message_date" href="https://t.me/chan/2"><time datetime="2026-10-30T11:22:47+00:00"></time></a>
  </div>
</div>
"""


def test_widget_posts():
    posts = _widget_posts(WIDGET)
    assert len(posts) == 1  # Not the service message
    header, body, date = posts[0]
    assert "https://t.me/chan/2" in header
    assert "Author: Chan" in header
    assert "Views: 1.2K" in header
    assert "Forwarded from: Other" in header
    assert date.isoformat() == "2026-10-30T11:22:47+00:00"
    assert body.count("Hello") == 1  # The nested text div only once
    assert "a.jpg" in body and "b.mp4" in body


def test_widget_without_posts():
    assert _widget_posts('<div class="tgme_widget_message_error">Post not found</div>') == []


def test_firecrawl_needed_timeout():
    error = ("Failed to scrape. The PDF has 603 pages ... increase the timeout parameter in "
             "your scrape request to at least 95450ms (96 seconds).")
    assert int(_NEEDED_TIMEOUT.search(error).group(1)) == 95450
