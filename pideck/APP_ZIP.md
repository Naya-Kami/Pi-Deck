# ZIPの中身を判定して試す（ローカルプレビュー）

Pi-Deck が ZIP の中のファイルを読み、静的ページか、どのサーバー側の実行環境を使うかを判定します。HTML・CSS・ブラウザー用 JavaScript は同じ ZIP に入れられます。サーバー側の対応言語が一つ入っていれば、画面で言語を選び直す必要はありません。

これは **作成者本人のコードを検証するための試用機能**です。通常の静的 ZIP 公開とは別で、LAN やインターネットには公開しません。他人から受け取った未確認の ZIP、秘密鍵、トークン、環境変数ファイル、個人データを入れないでください。複数のサーバー言語を実行・接続する構成は自動で決めません。

## 最初のセットアップ

開発ブランチのソースを展開した Linux 本体で次を実行します。専用データを使い、既存 Pi-Deck の管理パスワードやアプリ設定とは分かれています。

```sh
python3 pideck/server.py --dynamic-samples --zip-preview --init-password
python3 -u pideck/server.py --dynamic-samples --zip-preview
```

端末に表示されたループバックの管理 URL を同じ本体のブラウザーで開き、専用パスワードでログインします。ZIP を選ぶと、コードはまだ実行せず、中身を確認して「検出した言語」と「選んだ実行環境」を表示します。内容が自分のコードであることを確認し、起動ボタンを押します。穏当な用途でも汎用クラウド公開サービスとしては使わないでください。

静的 HTML だけなら Node.js や Docker は不要です。サーバー側を実行する場合は、Linux Docker Engine と有効な cgroup v2 制限が必要です。初回に、検出結果の実行環境に対応する固定イメージだけを準備します。以下は Ruby と判定された場合の例です。

```sh
python3 pideck/preview_zip_runtime.py --check
python3 pideck/preview_zip_runtime.py --prepare ruby
```

`--check` は Docker 接続だけを確認します。準備時のイメージ取得を除いて、ワーカーの外部ネットワークと依存パッケージの自動インストールは無効です。イメージを用意できない・制限を確認できない場合は起動できません。ホスト上で直接実行する代替経路はありません。

## 判定される構成

| ZIPのルートに置く入口 | 選ぶ環境 | 対応する形式 |
| --- | --- | --- |
| サーバー側の入口なし | 静的 HTML | HTML、CSS、ブラウザー用 JavaScript と静的アセット |
| `server.mjs` | Node.js | デフォルトでエクスポートした関数 |
| `server.mts` | TypeScript（Node.js） | デフォルトでエクスポートした関数。消去可能な型注釈のみ |
| `app.py` | Python | `def handle(request)` |
| `app.php` | PHP | `function handle(array $request)` |
| `app.rb` | Ruby | `def handle(request)` |
| `app.pl` | Perl | `sub handle` |

画面の入口は `public/index.html` またはルートの `index.html` です。個々のサーバー側ハンドラーは、`method`、`path`、`query`、`body` を受け取り、JSON で表現できる値を返します。ブラウザー用の JavaScript は、別のファイルに置いて同じプレビュー URL の `/api/app/…` にアクセスします。Node.js の実行サーバーを2つ立ち上げたり、Vite・React・Django・Laravel などのビルド、`npm install`・`pip install`・`composer install` を ZIP だけで再現する仕組みではありません。ビルド済みの静的成果物は従来の静的公開も利用できます。

たとえば Ruby の例は次の3ファイルです。

```text
app.rb
public/index.html
public/app.js
```

`app.rb`:

```ruby
def handle(request)
  { "message" => "Rubyからの返答", "path" => request["path"] }
end
```

`public/index.html`:

```html
<!doctype html>
<html lang="ja">
<meta charset="utf-8">
<title>ZIP プレビューの例</title>
<output id="result">読み込み中</output>
<script src="./app.js" defer></script>
```

`public/app.js`:

```js
fetch("/api/app/hello").then(r => {
  if (!r.ok) throw new Error("APIを取得できません");
  return r.json();
}).then(result => {
  document.querySelector("#result").textContent = result.message;
}).catch(err => {
  document.querySelector("#result").textContent = err.message;
});
```

Go・Java・Rust・C#・Lua・シェル等を見つけても、実行未対応のものを勝手に別の環境で動かしません。ブラウザー用の `.js` ファイルだけを理由に Node.js を起動しません。TypeScript の TSX や実行時変換を必要とする構文は対象外です（[Node.js の TypeScript 対応仕様](https://nodejs.org/download/release/latest-v24.x/docs/api/typescript.html)）。

## プレビューと公開の区別

起動したプレビューは管理画面と別のループバック URL で開きます。プレビューから Pi-Deck の管理 API を使う機能や、本体の既存の設定、Docker ソケットをアプリに渡す機能はありません。停止するとプレビューは終了します。通常の静的サイト公開の管理画面・ZIP形式はこの試作では変更しません。

## 手元で動かしたサンプル

`python3 examples/app-zip/build.py <空の出力フォルダー>` で、種類ごとに1個ずつ、7つの小さなサンプルZIPを作れます。出来上がった `hello-*.zip` を **1個ずつ** 選んでください。出力フォルダー全体をさらにZIPにして選ぶ手順ではありません。

確認したこと: 7種類で ZIP 選択・判定・個別のループバックプレビュー・停止をローカルHTTPとChromiumで確認しました。静的HTMLは実際に描画し、動的APIはテスト用ワーカーで置き換えました。自作の小さな処理関数は Node.js・TypeScript・Python・Perl のローカル実行、および PHP・Ruby のWASMで別途確認しました。実Dockerでの起動・制限・削除、Raspberry Pi実機、LAN公開は未確認です。
