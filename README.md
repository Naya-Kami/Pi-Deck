# Pi-Deck

## 作業一覧

- [ ] Raspberry Pi OS 64-bit 向けに、Uptime Kuma を含む初期アプリと、可能な範囲で OS 側の依存パッケージを同梱する。
- [ ] 初回起動と手動確認で必要ファイルを照合する。意図的にファイルが足りない状態も確認し、配布元と復旧方法が表示されるようにする。
- [ ] 確認済みの内容だけを使用手順にまとめ、GitHub 上の案内とダウンロードできる配布物を照合する。

Raspberry Pi OS 向けの自宅サーバー管理画面です。スマホや PC からコンテナの起動・停止、Web サイトの公開、バックアップ、Tailscale の設定ができます。

## ダウンロードとセットアップ

Raspberry Pi OS **64-bit（Trixie）** を主な対象にしています。オフライン版 `pideck-rpi-offline.zip` には Docker・Avahi の依存パッケージと、ARM64 の Nginx・Tailscale・Uptime Kuma を同梱しています。Trixie 以外や標準版 `pideck-rpi-server.zip` を使う場合は、セットアップが不足分をオンラインで取得します。Tailscale のアカウントへの接続や、アプリストアから追加するイメージの取得にはネット接続が必要です。[GitHub Releases](https://github.com/Naya-Kami/Pi-Deck/releases) · [標準版 ZIP](https://github.com/Naya-Kami/Pi-Deck/raw/refs/heads/main/pideck-rpi-server.zip)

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

5. 同じ LAN 内のブラウザで `http://HOST.local:8090` を開き、設定したパスワードでログインします。ホーム上部の「コピー」か、設定の「自宅URLコピー」で、Pi の LAN IP とポートを含む URL をコピーできます。

SD カードを使って本体へファイルを渡す場合は、ZIP 内の **`pideck/` フォルダ**を `bootfs` にコピーします。Imager が作ったファイルはそのまま使い、Pi を起動してから SSH または Pi の端末で `sudo bash /boot/firmware/pideck/sd_card_boot/pideck-firstboot.sh` を実行します。そのあと手順4のコマンドでパスワードを設定します。

## 管理画面でできること

| やりたいこと | 管理画面の操作 |
| --- | --- |
| アプリを追加する | 「アプリストア」→ 対象アプリの「インストール」→「インストールして起動」 |
| アプリを起動・停止・再起動する | ホームのアプリカードにあるスイッチで起動・停止。「コンテナ管理」には「起動」または「停止」と「再起動」があります。 |
| アプリの設定やログを見る | アプリの「設定」で表示名や公開ポート、表示されている環境変数を変更できます。Tailscale の設定には Exit Node の項目があります。「ログ」で実行ログを確認できます。 |
| サイトを公開・更新する | 「Webサーバー」→「ZIPからサイト公開」。開始ページを `index.html` または `index.htm` にします。公開後は対象カードの「開く」で確認し、「ZIP更新」または「HTML編集」で変更します。 |
| 配布ファイルと実行環境を確認する | 「設定」→「必要ファイルを確認」。不足や内容の違いがある場合は「入手方法」から配布元や導入方法を確認できます。 |
| 初期アプリの導入をやり直す | 「設定」→「セットアップと必要ファイル」で失敗理由を確認し、対象の「再試行」を押します。 |

初回セットアップとサービス起動時に、配布ファイル、同梱イメージ、OS 用パッケージを SHA-256 で照合します。管理画面を開けないときは、展開した ZIP の `bash ~/pideck-setup/install-pideck.sh --check` で不足・破損したファイルと入手先を確認できます。同じ版の ZIP を空のフォルダに展開してやり直してください。セットアップのログは `/var/log/pideck-firstboot.log`、起動時のログは `sudo journalctl -u pideck.service -n 50` で確認できます。[配布元のリポジトリ](https://github.com/Naya-Kami/Pi-Deck)

Wi-Fi が切れたときは画面に「再接続」が表示され、PiDeck は自動でも接続を試します。Pi の LAN IP が変わって古い URL が開かない場合は、`HOST.local` または新しい LAN IP で開き直してください。

## バックアップとデータ移行

1. 「設定」→「データごと保存」→「バックアップを作成」を押します。稼働中のコンテナはデータのコピー中だけ順番に停止し、完了したものから再開します。
2. ダウンロードした `pideck-data.tar.gz` を別の端末などに保管します。アプリの環境変数や保存データを含むため、アクセスを制限できる場所に置いてください。
3. 新しい SD カードへ移行する場合は、初期アプリの導入を省いて `sudo bash ~/pideck-setup/install-pideck.sh --restore` でセットアップします。PiDeck のパスワードを設定し、管理画面へログインしてください。移行先で Tailscale を起動する前に、旧 Pi の Tailscale を停止します。
4. 「設定」→「復元する」でバックアップを選びます。同名のアプリや保存データがある場合は、そのアプリをスキップして理由を表示します。

「設定だけ保存」で作った従来の JSON も「復元する」から読み込めます。サイトやコンテナの保存データの移行には `pideck-data.tar.gz` を使います。

## Tailscale Exit Node

1. 「VPN・Tailscale」で「Tailscale の接続状態」を確認します。未ログインの場合は「Tailscale にログイン」を押します。Auth Key を使う場合は、Tailscale のアプリカードの「設定」に入力します。
2. アプリカードの「設定」で「この Pi を Exit Node として提供」をオンにして保存します。
3. Tailscale 管理画面の対象端末で **Edit route settings → Use as exit node** を有効にします。PiDeck の「状態を確認」で「Exit Node を提供中」が表示されたら、同じ Tailnet に接続したスマホや PC の Tailscale アプリで Pi を Exit Node に選びます。[Tailscale の公式手順](https://tailscale.com/docs/features/exit-nodes/configure)

PiDeck の標準コンテナはユーザースペースでインターネット通信を転送します。外出先から PiDeck 管理画面の URL を直接開くには、Pi 本体にも Tailscale を設定します。[Tailscale のルーティング方式](https://tailscale.com/docs/reference/kernel-vs-userspace-routers)

## PC でデモを試す

ZIP を展開したディレクトリで実行し、同じ PC のブラウザで `http://127.0.0.1:8090` を開きます。デモではコンテナ操作をシミュレートします。

```sh
python3 pideck/server.py --demo --host 127.0.0.1 --port 8090 --data-dir ./demo-data
```

## テスト

ZIP を展開したディレクトリで実行します。

```sh
python3 pideck/tests/test_e2e.py
python3 pideck/tests/test_delivery.py
python3 pideck/tests/test_nginx_live.py
```

最後のテストは Docker または Podman を使って、実際の Nginx でサイトを配信・更新し、データの復元後も同じ URL から取得できることを確認します。

Docker または Podman、Chromium、Playwright が入った開発環境では `python3 pideck/tests/test_browser_live.py` で、管理画面のボタンから実際のコンテナを追加・起動・停止・再起動し、ポート変更、ログ表示、ZIP 公開・更新まで確認できます。
