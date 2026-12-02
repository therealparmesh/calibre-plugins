# Ebook Metadata Repair

Fix a book’s title, authors, publisher, publication date, language, series, and
cover using the ebook edition. The plugin edits your calibre library entry.
Your EPUB or Kindle file keeps its original contents.

## Install

[Download the plugin ZIP](https://github.com/therealparmesh/calibre-plugins/releases/download/ebook-metadata-repair-v1.0.0/ebook-metadata-repair-calibre-plugin.zip).
In calibre 9.19 or later, open **Preferences → Plugins → Load plugin from file**,
select the ZIP, add **Repair ebooks** to the main toolbar, and restart calibre.

## Repair books

Select one or more books and click **Repair ebooks**. Choose a mode for this batch.

- **Merge** corrects verified fields and keeps your comments, tags, ratings, and unrelated identifiers.
- **Wipe and rebuild** also clears those personal fields on verified books. After a complete lookup, it can clear bibliographic fields the stores couldn’t confirm.

The plugin checks Google Books, Amazon Kindle, then Barnes & Noble for the ebook
ISBN. If it can’t verify an ISBN, it can use a Kindle ASIN. Books it can’t identify
are skipped. A good matching cover stays in place. Open the results for details
about changes, conflicting editions, or unavailable stores.
