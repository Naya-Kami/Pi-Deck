# PiDeck

Raspberry Pi OS を主な対象にした自宅サーバー管理画面です。スマホや PC からコンテナの起動・停止、サイト公開、バックアップ、Tailscale の設定ができます。

## Raspberry Pi に常設してスマホや別の PC から管理する

Raspberry Pi OS **64-bit（Trixie）** を主な対象にしています。オフライン版 `pideck-rpi-offline.zip` には Docker・Avahi の依存パッケージと、ARM64 の Nginx・Tailscale・Uptime Kuma が入っています。Trixie 以外や標準版 `pideck-rpi-server.zip` を使う場合は、セットアップが不足分をオンラインで取得します。Tailscale のアカウントへの接続や、アプリストアから追加するイメージの取得にはネット接続が必要です。[オフライン版 ZIP](https://github.com/Naya-Kami/Pi-Deck/releases/latest/download/pideck-rpi-offline.zip) · [標準版 ZIP](https://github.com/Naya-Kami/Pi-Deck/raw/refs/heads/main/pideck-rpi-server.zip)

1. Raspberry Pi Imager で Raspberry Pi OS を書き込み、離れた PC から作業する場合は「リモートアクセス」で SSH を有効にします。Imager で設定したユーザー名とホスト名を使います。[Raspberry Pi Imager](https://www.raspberrypi.com/documentation/computers/imager.html)
2. PC から ZIP を Pi に送って SSH で接続します。`USER` と `HOST` は自分の設定に置き換えてください。`HOST.local` が見つからない場合は Pi の LAN IP を使います。

   ```sh
   scp pideck-rpi-offline.zip USER@HOST.local:
   ssh USER@HOST.local
   ```

3. Pi で展開してインストーラーを実行します。標準版を使う場合は、上と下のコマンドで ZIP 名を `pideck-rpi-server.zip` に置き換えます。既存の PiDeck の更新も同じ手順です。

   ```sh
   python3 -m zipfile -e ~/pideck-rpi-offline.zip ~/pideck-setup
   sudo bash ~/pideck-setup/install-pideck.sh
   ```

4. 初回はインストーラーの最後に PiDeck のパスワードを設定します。端末なしでセットアップした場合など、あとから設定するときは次を実行します。

   ```sh
   sudo python3 /opt/pideck/server.py --init-password --data-dir /var/lib/pideck
   ```

5. 同じ LAN 内のスマホや PC のブラウザで `https://HOST.local:8090` を開きます。初回は下記の手順で証明書を確認してから、設定したパスワードでログインします。ホーム上部の「コピー」か、設定の「自宅URLコピー」で `https://192.168.1.45:8090` のように、Pi の現在の LAN IP とポートを含む URL をコピーできます。

**管理用 HTTPS の初回設定**　PiDeck は LAN 待受の初回起動時に、その Pi 専用の自己署名サーバー証明書を作成します。Pi 本体または確認済みの SSH 接続で下記を実行し、ブラウザーの証明書詳細に表示される SHA-256 指紋と照合してから、その証明書を信頼してください。端末への証明書登録や組織の CA が必要な場合は、利用端末が信頼している証明書と秘密鍵の絶対パスをサービスの環境変数 `PIDECK_TLS_CERT`・`PIDECK_TLS_KEY` に指定して再起動できます。旧版から更新した端末では HTTPS の URL でログインし直してください。

```sh
sudo openssl x509 -in /var/lib/pideck/tls/server.crt -noout -fingerprint -sha256 -dates
```

自動生成の証明書は1年間有効です。有効期限や接続先の IP が変わった際は、有効な証明書を指定するか、サービスを停止してデータフォルダーの `tls` を別名で保管し、再起動後に新しい指紋を確認します。ユーザーサービスの標準データフォルダーは `~/.pideck` です。管理用 API のログイン応答の `token` は、同じ管理 URL の API にのみ `Authorization: Bearer <token>` として送ります。

新しく設定する管理パスワードは15文字以上です。旧版のパスワードは引き続き使え、ログイン時に保存済みハッシュを更新します。パスワードの変更とロック解除設定には現在のパスワードが必要です。

認証設定 `auth.json` の破損や読み込みエラーがある場合は管理操作を停止します。復旧は Pi 本体または SSH からサービスを停止し、元のファイルを非公開の場所に保管して正常な控えを戻してください。控えがなければ、元のファイルを退避した状態で上記の `--init-password` を実行し、設定が成功してからサービスを起動します。

**オフライン版を SD カードで渡す場合**は、Linux PC でカードの `rootfs` を開き、`var/tmp/` に ZIP をコピーします。Pi の起動後、手順3の展開元に `/var/tmp/pideck-rpi-offline.zip` を指定してください。Windows や macOS では、USB メモリで ZIP を Pi のホームフォルダーに渡すか、手順2の `scp` を使えます。オフライン版の展開には標準の 512 MiB の `bootfs` を超える容量が必要です。

**標準版を SD カードで渡す場合**は、空き容量を確認して ZIP 内の `pideck/` フォルダを `bootfs` にコピーします。Imager が作ったファイルはそのまま使い、Pi を起動してから SSH または Pi の端末で `sudo bash /boot/firmware/pideck/sd_card_boot/pideck-firstboot.sh` を実行します。そのあと手順4のコマンドでパスワードを設定します。

## Linux デスクトップで PiDeck を開く

**Ubuntu・Debian・Raspberry Pi OS でデスクトップを使っている方は、初回は `pideck-desktop.deb`、次回からはアプリ一覧の「PiDeck」を開きます。**

1. **[pideck-desktop.deb をダウンロード](https://github.com/Naya-Kami/Pi-Deck/raw/refs/heads/main/pideck-desktop.deb)**
2. ファイル管理アプリで「ダウンロード」を開き、**`pideck-desktop.deb` をダブルクリック**します。「インストール」を押します。パスワードを求められたら、Linux の管理者パスワードを入力します。
3. **アプリ一覧で「PiDeck」と検索してクリック**します。ブラウザに PiDeck の「ホーム」が表示されたら起動完了です。ブラウザが開かないときは、小さな PiDeck ウィンドウの **「管理画面を開く」** を押してください。

**使い終わったら**、小さなウィンドウの「PiDeck を終了」を押します。ブラウザのタブだけ閉じた場合は、そのウィンドウからもう一度開けます。すでに別の方法で PiDeck が起動していた場合は「閉じる」と表示されます。

デスクトップ版はこの本体から管理するための配布版です。Python 3.10 以上に対応した OS を使い、初回は必要なソフトを取得するためインターネットに接続してください。PiDeck を終了しても、起動したコンテナはそれぞれ動き続けます。

既にデスクトップ版をお使いの場合は、小さなウィンドウの「PiDeck を終了」を押し、最新版の `pideck-desktop.deb` を開いて更新します。その後、アプリ一覧の「PiDeck」を開き直してください。

### 初めて管理画面を開いたら

1. ホームの **「Web ページを作る」** を押します。すでにアプリがある場合は、左の「Webサーバー」から同じボタンを押せます。
2. **タイトル**に「今週のお知らせ」、**本文**に「土曜日は10時に集合します。」など、表示したい文章を入力します。改行も使えます。「公開前に見え方を確認」で文章を読み返せます。
3. **「ページを公開」→「ページを開く」** を押します。入力した文章がブラウザに表示されたら完了です。ページは同じネットワークの端末からも開ける場合があります。
4. 書き直すときは、ホームの対象ページで **「ページを編集」→「変更を保存」** を押します。同じアドレスで内容が更新されます。

### GitHub の「Code → Download ZIP」で保存した場合

保存した `Pi-Deck-main.zip` を展開し、**`README.md` と `pideck-desktop.deb` が並ぶフォルダー**を開きます。デスクトップ版を使う場合は、中にある **`pideck-desktop.deb`** をダブルクリックして上の手順に進んでください。

Python 3.10 以上がある Linux では、インストールせずに、このフォルダーからも起動できます。フォルダーの余白を右クリックして「端末で開く」を選び、次の1行を入力して Enter を押します。Git で取得したフォルダーでも同じです。

```sh
python3 .
```

最後のドット（`.`）まで入力します。端末を開いたまま、**同じ本体のブラウザで [PiDeck の管理画面](http://127.0.0.1:8090) を開きます**。

### 配布ファイル `pideck-rpi-server.zip` だけを保存した場合

[サーバー版 ZIP をダウンロード](https://github.com/Naya-Kami/Pi-Deck/raw/refs/heads/main/pideck-rpi-server.zip)し、保存先のフォルダーで「端末で開く」を選びます。Python 3.10 以上なら ZIP のまま次の1行で起動できます。

```sh
python3 pideck-rpi-server.zip
```

同じ本体のブラウザで **[PiDeck の管理画面](http://127.0.0.1:8090)** を開きます。展開済みなら `install-pideck.sh` と `pideck/` があるフォルダーで `python3 .` を実行できます。端末から起動した場合、終了は **Ctrl+C**、次回も起動は同じコマンドです。設定とアプリのデータは `~/.pideck` に保存されます。

### 起動で迷ったとき

同じデータフォルダーは、同時に1つの PiDeck で使用できます。「データフォルダーを使用中」と表示された場合は起動済みの管理画面を開いてください。

| こんなとき | 次にすること |
| --- | --- |
| `.deb` を開くと中のファイルが表示される | ファイルを右クリックし、「別のアプリで開く」から「ソフトウェアのインストール」や「アプリセンター」を選びます。見つからない場合は保存先のフォルダーで「端末で開く」を選び、`sudo apt install ./pideck-desktop.deb` を実行します。完了したらアプリ一覧から「PiDeck」を開きます。 |
| HTML を開いて「本体で PiDeck を開く」と出た | 本体で PiDeck を起動し、「本体の管理画面を開く」を押します。 |
| 端末に「ポートは使用中」と出た | まず本体で上記の URL を開き、すでに PiDeck が動いているか確認します。別のサービスが使っている場合は `python3 pideck-rpi-server.zip --port 8091` と入力し、端末に出た URL を開きます。 |
| 「アプリを動かす準備が必要です」と出た | 「本体の状態を確認する」を押し、Docker / Podman の行を確認します。表示された手順のあと「必要ファイルを確認」をもう一度押します。 |
| 最初のアプリを追加したい | ホームの「アプリを追加」から選び、「インストールして起動」を押します。 |
| アプリが動かない | 「コンテナ管理」→ 対象アプリの「ログ」で直近120行を確認できます。「再読込」で最新分を取得し、キーワードで絞り込めます。 |
| PiDeck 自体の起動状況を知りたい | デスクトップ版はホームフォルダーの `~/.local/state/pideck/startup.log`（標準の保存先）、ZIP 版は起動した端末を確認します。下のインストーラーで導入した場合は Pi の端末で `journalctl -u pideck.service -n 50 --no-pager`、初回セットアップの記録は `sudo tail -n 50 /var/log/pideck-firstboot.log` で見られます。 |

## 管理画面でできること

| やりたいこと | 管理画面の操作 |
| --- | --- |
| アプリを追加する | 「アプリストア」→ 対象アプリの「インストール」→「インストールして起動」 |
| アプリを起動・停止・再起動する | ホームのアプリカードにあるスイッチで起動・停止。「コンテナ管理」には「起動」または「停止」と「再起動」があります。 |
| アプリの設定やログを見る | アプリの「設定」で表示名や公開ポート、表示されている環境変数を変更できます。Tailscale の設定には Exit Node の項目があります。「ログ」で実行ログを確認できます。 |
| 文章からページを作る・書き直す | 「Webサーバー」→「Web ページを作る」。公開後はアプリカードの「ページを編集」から変更できます。 |
| 手元のサイトを ZIP で公開・更新する | 「Webサーバー」で ZIP を選び、公開ポートを決めます。[ZIP から最初の Web サイトを公開する](#zip-から最初の-web-サイトを公開する) |
| 配布ファイルと実行環境を確認する | 「設定」→「必要ファイルを確認」。不足や内容の違いがある場合は「入手方法」から配布元や導入方法を確認できます。 |
| 初期アプリの導入をやり直す | 「設定」→「セットアップと必要ファイル」で失敗理由を確認し、対象の「再試行」を押します。 |

初回セットアップと毎回の起動時に、配布に含まれるアプリファイル、同梱イメージ、OS 用パッケージを SHA-256 で照合します。管理画面を開けないときは `bash ~/pideck-setup/install-pideck.sh --check` で展開済み ZIP を、`sudo bash /opt/pideck/check-release.sh` で Pi に導入済みのファイルを確認できます。不足や破損が表示されたら、表示先から同じ版の ZIP を取得し、空のフォルダーへ展開してインストールし直してください。セットアップのログは `/var/log/pideck-firstboot.log`、起動時のログは `sudo journalctl -u pideck.service -n 50` で確認できます。[配布元のリポジトリ](https://github.com/Naya-Kami/Pi-Deck)

Wi-Fi が切れたときは画面に「再接続」が表示され、PiDeck は自動でも接続を試します。Pi の LAN IP が変わって古い URL が開かない場合は、`HOST.local` または新しい LAN IP で開き直してください。

### ZIP から最初の Web サイトを公開する

1. `index.html`（または `index.htm`）と、ページで使う CSS・JavaScript・画像を、フォルダー構成を保ったまま ZIP にまとめます。
2. PiDeck の「Webサーバー」で「ZIPからサイト公開」を押すか、ZIP を画面にドラッグ＆ドロップします。
3. サイト識別名と空いている公開ポートを確認して「公開してページを開く」を押します。ZIP 内のページが同じタブで開きます。
4. ブラウザーの「戻る」で管理画面に戻れます。もう一度見るときはサイトのカードの「開く」を押します。公開ポートに `8085` を選んだ場合、同じ LAN の端末から `http://HOST.local:8085` で開けます。`8090` は PiDeck の管理画面用です。

フォルダーごと圧縮できます。公開フォルダーの直下に HTML が1つだけなら、たとえば `home.html` でも表示できます。複数のページがある場合はトップを `index.html` または `index.htm` にします。React や Vue などはビルド済みの静的ファイルを使ってください。プロジェクト内に `dist/`・`build/`・`out/` のいずれかとそのトップページがあれば、そのフォルダーを公開します。

公開用 ZIP には配信用のファイルだけを入れてください。`.env` 系、`.git`、秘密鍵などを検出するとアップロードを拒否します。更新時は公開中のサイトが維持されます。旧版の管理対象サイトも起動時に確認し、該当ファイルはデータフォルダーの `site-quarantine/` に保管します。すでに公開した認証情報は発行元で更新してください。

サイト全体を差し替えるときは、必要なファイルをすべて含む新しい ZIP を作り、同じカードの「ZIP更新」からアップロードします。独自の HTML を編集するときは、対象のカードで「ページを編集」→「HTML編集」を選びます。サイトが開かない場合は、カードの稼働状態と「ログ」を確認してください。

## バックアップとデータ移行

1. 「設定」→「データごと保存」→「バックアップを作成」を押します。稼働中のコンテナはデータのコピー中だけ順番に停止し、完了したものから再開します。
2. ダウンロードした `pideck-data.tar.gz` を別の端末などに保管します。アプリの環境変数や保存データを含むため、アクセスを制限できる場所に置いてください。
3. 新しい SD カードへ移行する場合は、初期アプリの導入を省いて `sudo bash ~/pideck-setup/install-pideck.sh --restore` でセットアップします。PiDeck のパスワードを設定し、管理画面へログインしてください。移行先で Tailscale を起動する前に、旧 Pi の Tailscale を停止します。
4. 「設定」→「復元する」でバックアップを選びます。同名のアプリや保存データがある場合は、そのアプリをスキップして理由を表示します。

「設定だけ保存」、アプリ一覧、コマンド表示では、一部のホスト名や動作フラグなど、公開できると定義した環境変数だけ値を表示します。その他はマスクされます。設定だけを復元した場合、必要な非公開の値はアプリの設定で再入力してください。完全バックアップには復元用の元の値が入っています。旧版で作成した JSON に認証情報が含まれる場合は、新しい版で作り直し、共有済みの認証情報は発行元で更新してください。

「設定だけ保存」の JSON から復元すると、保存時に停止中だったアプリは停止したまま登録されます。起動状態の記録がない旧形式の JSON は従来どおりアプリを起動します。サイトやコンテナの保存データの移行には `pideck-data.tar.gz` を使います。

## Tailscale Exit Node

1. 「VPN・Tailscale」で「Tailscale の接続状態」を確認します。未ログインの場合は「Tailscale にログイン」を押します。Auth Key を使う場合は、Tailscale のアプリカードの「設定」に入力します。
2. アプリカードの「設定」で「この Pi を Exit Node として提供」をオンにして保存します。
3. Tailscale 管理画面の対象端末で **Edit route settings → Use as exit node** を有効にします。PiDeck の「状態を確認」で「Exit Node を提供中」が表示されたら、同じ Tailnet に接続したスマホや PC の Tailscale アプリで Pi を Exit Node に選びます。[Tailscale の公式手順](https://tailscale.com/docs/features/exit-nodes/configure)

PiDeck の標準コンテナはユーザースペースでインターネット通信を転送します。外出先から PiDeck 管理画面の URL を直接開くには、Pi 本体にも Tailscale を設定します。[Tailscale のルーティング方式](https://tailscale.com/docs/reference/kernel-vs-userspace-routers)

## テスト

ZIP を展開したディレクトリで実行します。

```sh
python3 pideck/tests/test_e2e.py
python3 pideck/tests/test_delivery.py
python3 pideck/tests/test_page_editor.py
python3 pideck/tests/test_nginx_live.py
```

最後のテストは Docker または Podman を使って、実際の Nginx でサイトを配信・更新し、データの復元後も同じ URL から取得できることを確認します。

Docker または Podman、Chromium、Playwright が入った開発環境では `python3 pideck/tests/test_browser_live.py` で、管理画面のボタンを通して実際のコンテナ操作と Web サイトの公開・更新を確認できます。
