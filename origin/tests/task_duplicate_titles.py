"""Made-up title pairs for `origin.services.task_duplicates` (MIP-4096).

`HELD_OUT` was written BEFORE the rule and is only measured, never tuned against. `TUNING` is the
half the thresholds and word lists were chosen on. Each group is `(language, pairs)`, and each
pair is `(existing title, new title)`.

`SAME_WORDS`: the same job, said again or reordered. `OTHER_WORDS`: the same job in other words,
which a word rule is expected to miss. `DIFFERENT`: two jobs, many of them close on purpose.
"""

HELD_OUT = {
    "SAME_WORDS": [
        ("en", "Export the invoice list as CSV", "CSV export for the invoice list"),
        ("en", "Login page crashes on Safari", "Safari: login page crashes"),
        ("en", "Add dark mode to settings screen", "Settings screen dark mode"),
        (
            "en",
            "Rate limit the password reset endpoint",
            "Password reset endpoint needs a rate limit",
        ),
        ("en", "Email notifications are sent twice", "Email notification sent twice"),
        ("en", "Upgrade Postgres to version 16", "Postgres upgrade to version 16"),
        ("en", "Show unread count on the sidebar", "Sidebar should show the unread count"),
        ("ja", "請求書一覧をCSVでエクスポートする", "CSVで請求書一覧をエクスポート"),
        ("ja", "ログイン画面がクラッシュする", "ログイン画面のクラッシュ"),
        ("ja", "パスワード再設定メールが届かない", "パスワードの再設定メールが届きません"),
        ("ja", "通知が二重に送信される", "通知の二重送信を修正"),
        ("ja", "ダッシュボードの表示速度を改善", "ダッシュボード表示速度の改善"),
        ("ja", "ユーザー招待の有効期限を延長する", "ユーザ招待の有効期限の延長"),
        ("mixed", "iOSアプリでpush通知が届かない", "Push通知がiOSアプリで届かない"),
        ("mixed", "Slack連携の設定画面を作る", "Slack連携 設定画面の作成"),
        ("mixed", "CI のテストが timeout する", "CIテストのtimeout対応"),
        ("mixed", "Stripe webhook の再送処理", "Stripe の webhook 再送を処理する"),
        ("mixed", "ＣＳＶインポートの文字化け", "CSVインポートで文字化けする"),
    ],
    "OTHER_WORDS": [
        ("en", "Two-factor sign-in", "2FA for accounts"),
        ("en", "Search is slow", "Speed up finding things"),
        ("en", "Remember me on the sign-in form", "Keep users logged in"),
        ("ja", "二段階認証を入れる", "2FAに対応する"),
        ("ja", "検索が遅い", "絞り込みの性能改善"),
        ("mixed", "ダークモード対応", "Dark theme support"),
    ],
    "DIFFERENT": [
        ("en", "Export the invoice list as CSV", "Import the invoice list from CSV"),
        ("en", "Add dark mode to settings screen", "Add dark mode to calendar screen"),
        ("en", "Dark mode on web", "Dark mode on phone"),
        ("en", "Add file upload to chat", "Remove file upload from chat"),
        ("en", "Add CSV export for tasks", "Fix CSV export for tasks"),
        ("en", "Password reset email", "Write tests for password reset email"),
        ("en", "Phone app settings screen theme colors", "Phone app calendar screen theme colors"),
        ("en", "Release 1.4 checklist", "Release 1.5 checklist"),
        ("en", "Checkout redesign", "Checkout redesign: mobile layout"),
        ("en", "Notify assignee when a task is closed", "Notify reporter when a task is reopened"),
        ("ja", "請求書のCSVエクスポート", "請求書のCSVインポート"),
        ("ja", "設定画面のダークモード対応", "予定表画面のダークモード対応"),
        ("ja", "チャットのファイル添付を追加", "チャットのファイル添付を削除"),
        ("ja", "ログイン画面の修正", "メール送信の修正"),
        ("ja", "ユーザー一覧の検索機能", "ユーザー詳細の編集機能"),
        ("ja", "決済エラーの調査", "決済エラーの修正"),
        ("ja", "週次レポート第1回", "週次レポート第2回"),
        ("mixed", "Web版の通知設定", "iOS版の通知設定"),
        ("mixed", "API の rate limit を追加", "API の logging を追加"),
        ("mixed", "Slack連携の設定画面", "GitHub連携の設定画面"),
    ],
}

TUNING = {
    "SAME_WORDS": [
        ("en", "Invite members by email", "Invite members by e-mail"),
        ("en", "Log-in page is blank", "Blank login page"),
        ("en", "C++ client crashes on start", "C++ client crash on start"),
        ("en", "Calendar events show the wrong time zone", "Wrong time zone on calendar events"),
        ("en", "Add keyboard shortcuts to the task board", "Task board keyboard shortcuts"),
        ("en", "Avatar upload fails for large images", "Uploading large avatar images fails"),
        ("en", "Archive old projects automatically", "Automatically archive old projects"),
        ("en", "Sprint burndown chart is empty", "Empty burndown chart in sprint"),
        ("ja", "プロフィール画像のアップロードに失敗する", "プロフィール画像アップロードの失敗"),
        ("ja", "タスクの並び替えが保存されない", "タスク並び替えが保存されません"),
        ("ja", "管理画面に監査ログを追加", "監査ログを管理画面に表示する"),
        ("ja", "招待メールの文面を見直す", "招待メール文面の見直し"),
        ("mixed", "GitHub連携でPRが表示されない", "PRがGitHub連携で表示されない"),
        ("mixed", "Google カレンダーの同期エラー", "Googleカレンダー同期のエラー"),
        ("mixed", "OAuth token の自動更新", "OAuth tokenを自動で更新する"),
    ],
    "DIFFERENT": [
        ("en", "Sort tasks by due date", "Sort tasks by priority"),
        ("en", "Enable two-factor sign-in", "Disable two-factor sign-in"),
        ("en", "API for listing projects", "Document the API for listing projects"),
        ("en", "Onboarding checklist", "Design the onboarding checklist"),
        ("en", "Fix avatar upload on iOS", "Fix avatar upload on Android"),
        ("en", "Follow-ups 2: review comments", "Follow-ups 3: review comments"),
        ("en", "Login page", "Login rate limit"),
        ("en", "Checkout redesign", "Checkout redesign launch"),
        ("en", "Dark mode", "Dark mode on phone"),
        # Found by the review of the pull request, not by the first rule.
        ("en", "Sign up page layout", "Sign in page layout"),
        ("en", "Log in button color", "Log out button color"),
        (
            "en",
            "Do not send invoice emails to archived users",
            "Send invoice emails to archived users",
        ),
        ("en", "C++ client crash", "C# client crash"),
        ("mixed", "Добавить CSV export отчётов", "Изменить CSV export пользователей"),
        ("en", "Café menu page", "Cafe price page"),
        ("ja", "タスクを期限で並び替える", "タスクを優先度で並び替える"),
        ("ja", "招待メールの送信", "招待リンクの削除"),
        ("ja", "通知設定画面のデザイン", "通知設定画面の実装テスト"),
        ("ja", "管理画面の追加", "管理画面の修正"),
        ("mixed", "iOSアプリのログイン", "Androidアプリのログイン"),
        ("mixed", "PDF出力の対応", "PDF出力のテスト"),
    ],
}
