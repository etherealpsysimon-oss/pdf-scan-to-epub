# 发布到 PyPI（一次性配置 + 发布流程）

本项目通过 **PyPI Trusted Publishing（OIDC）** 发布，不需要把 API Token 存进 GitHub Secrets。
发布工作流：`.github/workflows/publish-pypi.yml`（手动触发）。

## 1. 一次性配置

### 1.1 PyPI / TestPyPI 的 Trusted Publisher

1. 注册 [PyPI](https://pypi.org/) 与 [TestPyPI](https://test.pypi.org/) 账号，并开启 2FA。
2. 在 PyPI → **Account settings → Publishing** 添加 **pending trusted publisher**：

   | 字段 | 值 |
   |---|---|
   | PyPI Project Name | `pdf-scan-to-epub` |
   | Owner | `etherealpsysimon-oss` |
   | Repository name | `pdf-scan-to-epub` |
   | Workflow name | `publish-pypi.yml` |
   | Environment name | `pypi` |

3. 在 TestPyPI 用同样字段添加一个，Environment name 填 `testpypi`。

### 1.2 GitHub 仓库环境

仓库 **Settings → Environments** 新建两个环境：`pypi` 与 `testpypi`（无需 Secret；
可选设置 required reviewers 防止误发布）。

## 2. 发布流程

1. 更新版本号（两处必须同步，CI 有测试强制）：
   - `pyproject.toml` 的 `version`
   - `pdfscan2epub/__init__.py` 的 `__version__`
2. 更新 `CHANGELOG.md`，提交并推送。
3. 在 GitHub → **Actions → Publish to PyPI → Run workflow**：
   - 先选 `testpypi` 验证；
   - 验证通过后再选 `pypi`。
4. 验证安装：

```bash
# TestPyPI（需要 --extra-index-url 才能装到依赖）
pip install -i https://test.pypi.org/simple/ --extra-index-url https://pypi.org/simple/ pdf-scan-to-epub
# PyPI
pip install pdf-scan-to-epub
pdf2epub doctor
```

5. 打 tag 并在 GitHub 建 Release（当前手动流程）：

```bash
git tag v1.2.0
git push origin v1.2.0
gh release create v1.2.0 --title "v1.2.0" --notes-file <发布说明>.md
```

## 3. 备选：Token 上传（OIDC 不可用时）

```bash
python -m build
twine check dist/*
TWINE_USERNAME=__token__ TWINE_PASSWORD=pypi-xxxx python -m twine upload dist/*
```

（Token 只在本机使用，不要提交进仓库。）

## 4. 注意事项

- PyPI 的 long description 来自 `README.en.md`（`pyproject.toml` 的 `readme` 字段），
  其中链接使用绝对 URL；修改英文 README 后需重新构建发布。
- 版本号一旦上传不可覆盖：PyPI 同一版本不能重复上传，发错了只能升版本号。
- 许可证为 AGPL-3.0-or-later；`LICENSE` 会随 sdist/wheel 一起发布。
