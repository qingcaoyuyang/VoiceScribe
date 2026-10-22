"""VoiceScribe —— 本地优先的录音转写 + 声纹认名工作台。"""

# 版本号**单一事实源**：pyproject.toml / CHANGELOG.md / 界面右上角 / GitHub Release
# 全部以这一行为准。发版请用 ./release.sh（它会同步 bump 这一行并写更新说明），
# 不要手改 —— 手改就会出现「界面显示一版、代码是另一版」。
__version__ = "0.16.16"

# 界面右上角显示形如「v0.3.0 · 397059b」：版本号 + 当前提交短 sha。
# git_rev 由 /api/health 现算（见 src/api/app.py），不写死在这里，避免每次提交都要改源码。
