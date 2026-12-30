#!/bin/bash
# Run with /bin/bash on a fresh Apple silicon Mac. Never merge two books.
set -euo pipefail
umask 077
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
cd "$(dirname "$0")"
stop() { echo "$1" >&2; exit 1; }
[[ "$(uname -m)" == arm64 ]] || stop "Open native Terminal on an Apple silicon Mac."
[[ "$HOME" == /* && "$HOME" != / && -d "$HOME" ]] || stop "Use a personal Mac account."
data="$HOME/Library/Application Support/BalancedBooksRE"
app="$HOME/Applications/BalancedBooksRE.app"
market="$HOME/BBRE-Local"
for target in "$data" "$app" "$market"; do
    [[ ! -e "$target" && ! -L "$target" ]] || stop "Already exists. Preserve it and use a fresh account. $target"
done
[[ -z "$(find Data BBRE-Local -type l -print -quit)" ]] || stop "Unexpected link in recovery files."
shasum -a 256 -c SHA256SUMS
book='@BOOK@'
query() { sqlite3 -init /dev/null -readonly "file:Data/Company.db?immutable=1" "$1"; }
[[ "$(query 'PRAGMA integrity_check;')" == ok ]] || stop "Database integrity check failed."
foreign=$(query 'PRAGMA foreign_key_check;')
[[ -z "$foreign" ]] || stop "Foreign key check failed."
[[ "$(query 'SELECT version_num FROM alembic_version;')" == '@SCHEMA@' ]] || stop "Unexpected database revision."
[[ "$(query 'SELECT count(*) FROM transactions;')" == '@COUNT@' ]] || stop "Transaction count changed."
hash=$(tr -d '\r\n' < Data/company.token | shasum -a 256 | cut -d ' ' -f 1)
[[ "$(query "SELECT token_hash FROM api_tokens WHERE label='BalancedBooksRE local Codex' AND is_active=1;")" == "$hash" ]] || stop "Credential does not match this database."

stage=$(mktemp -d "$HOME/.BBRE-restore.XXXXXXXX")
echo "Preparing in $stage"
ditto -x -k Mac-App.zip "$stage"
codesign --verify --deep --strict "$stage/BalancedBooksRE.app"
mkdir -m 700 "$stage/books"
if [[ "$book" == portfolio.db ]]; then
    db="$stage/books/portfolio.db"
    token="$stage/books/ai-connection.token"
else
    mkdir -m 700 "$stage/books/companies"
    db="$stage/books/companies/$book"
    token="$db.token"
fi
install -m 600 Data/Company.db "$db"
install -m 600 Data/company.token "$token"
install -m 600 Data/settings.env Data/companies.json Data/active-company.json "$stage/books/"
cmp Data/Company.db "$db"
cmp Data/company.token "$token"
ditto BBRE-Local "$stage/BBRE-Local"
chmod -R go-rwx "$stage/BBRE-Local"
chmod 700 "$stage/BBRE-Local/plugins/bbre/scripts/start-bbre"
mkdir -p "$HOME/Applications" "$HOME/Library/Application Support"
# Refuse to merge even if a destination appeared during validation.
publish() {
    [[ ! -e "$2" && ! -L "$2" ]] || stop "Destination appeared during restore. Stopped."
    mv -n "$1" "$2"
    [[ ! -e "$1" ]] || stop "Could not install $2"
}
publish "$stage/BalancedBooksRE.app" "$app"
publish "$stage/BBRE-Local" "$market"
publish "$stage/books" "$data"
rmdir "$stage"
echo "Restored $book. Follow RESTORE.txt to reconnect the BBRE plugin."
