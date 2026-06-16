/**
 * Electron 主进程：视频字幕翻译工具桌面外壳。
 *
 * 职责：
 *   1. 选一个空闲端口，启动 Python 后端（开发/启动器态 = uv run；打包态 = 内置后端 exe）。
 *   2. 轮询 /api/health 直到后端就绪，期间显示加载页，避免白屏。
 *   3. 后端就绪后窗口加载 http://127.0.0.1:port，内容区固定宽度 1300。
 *   4. 应用退出时彻底结束后端子进程（含子孙进程）。
 *   5. 暴露原生视频文件选择对话框给渲染进程（preload + IPC）。
 *
 * 运行：
 *   npm start         开发/启动器：用本机 uv 运行源码后端
 *   npm run dist      打出便携 exe（启动器：双击即启动，依赖本机 uv + ffmpeg + 源码）
 */

const { app, BrowserWindow, Menu, dialog, ipcMain, shell } = require("electron");
const { spawn, execFile } = require("child_process");
const path = require("path");
const fs = require("fs");
const net = require("net");
const http = require("http");

const CONTENT_WIDTH = 1300; // 窗口内容区固定宽度
const IS_PACKAGED = app.isPackaged || process.env.VT_FORCE_PACKAGED === "1";

let backendProc = null;
let backendPort = 0;
let win = null;

/** 解析项目根：含 pyproject.toml 且含 video_translate/run.py 的目录。 */
function findProjectRoot() {
  if (process.env.VT_PROJECT_ROOT) return process.env.VT_PROJECT_ROOT;
  const bases = [];
  if (process.env.PORTABLE_EXECUTABLE_DIR) bases.push(process.env.PORTABLE_EXECUTABLE_DIR);
  bases.push(path.resolve(__dirname, "..", "..")); // desktop/ → 上两级
  bases.push(process.cwd());
  for (const base of bases) {
    let dir = base;
    for (let i = 0; i < 8; i++) {
      if (
        fs.existsSync(path.join(dir, "pyproject.toml")) &&
        fs.existsSync(path.join(dir, "video_translate", "run.py"))
      ) {
        return dir;
      }
      const parent = path.dirname(dir);
      if (parent === dir) break;
      dir = parent;
    }
  }
  return path.resolve(__dirname, "..", "..");
}

const PROJECT_ROOT = findProjectRoot();

/** 申请一个空闲的本地端口。 */
function getFreePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.on("error", reject);
    srv.listen(0, "127.0.0.1", () => {
      const { port } = srv.address();
      srv.close(() => resolve(port));
    });
  });
}

/** 启动后端子进程：返回 ChildProcess。 */
function startBackend(port) {
  // 打包态若存在内置后端 exe（自包含构建）则优先用之
  const bundled = path.join(
    process.resourcesPath || "",
    "backend",
    process.platform === "win32" ? "VideoTranslate-backend.exe" : "VideoTranslate-backend"
  );
  if (IS_PACKAGED && fs.existsSync(bundled)) {
    return spawn(bundled, ["--no-open", "--port", String(port)], {
      cwd: path.dirname(bundled),
      windowsHide: true,
    });
  }
  // 启动器/开发态：用 uv 运行源码后端
  return spawn(
    "uv",
    ["run", "python", "video_translate/run.py", "--no-open", "--port", String(port)],
    { cwd: PROJECT_ROOT, shell: process.platform === "win32", windowsHide: true }
  );
}

/** 轮询健康检查，直到后端就绪或超时。 */
function waitForBackend(port, timeoutMs = 60000) {
  const start = Date.now();
  return new Promise((resolve, reject) => {
    const probe = () => {
      const req = http.get(
        { host: "127.0.0.1", port, path: "/api/health", timeout: 1500 },
        (res) => {
          res.resume();
          if (res.statusCode === 200) return resolve();
          retry();
        }
      );
      req.on("error", retry);
      req.on("timeout", () => {
        req.destroy();
        retry();
      });
    };
    const retry = () => {
      if (Date.now() - start > timeoutMs) {
        return reject(new Error("后端启动超时（60s）"));
      }
      setTimeout(probe, 400);
    };
    probe();
  });
}

/** 彻底结束后端子进程（Windows 需连同子孙进程）。 */
function killBackend() {
  if (!backendProc || backendProc.killed) return;
  const pid = backendProc.pid;
  try {
    if (process.platform === "win32" && pid) {
      execFile("taskkill", ["/pid", String(pid), "/T", "/F"]);
    } else {
      backendProc.kill("SIGTERM");
    }
  } catch (_) {
    /* 忽略清理异常 */
  }
  backendProc = null;
}

async function createWindow() {
  Menu.setApplicationMenu(null); // 去掉默认菜单栏

  win = new BrowserWindow({
    useContentSize: true, // width/height 指网页内容区尺寸，与 CSS 宽度对齐
    width: CONTENT_WIDTH,
    height: 860,
    minWidth: CONTENT_WIDTH,
    minHeight: 600,
    backgroundColor: "#ECE6D6", // 护眼米黄，规避启动白屏
    show: true,
    autoHideMenuBar: true,
    icon: path.join(__dirname, "build", "icon.ico"),
    title: "视频字幕翻译",
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });

  // 外部链接用系统浏览器打开，不在应用内导航
  win.webContents.setWindowOpenHandler(({ url }) => {
    shell.openExternal(url);
    return { action: "deny" };
  });

  await win.loadFile(path.join(__dirname, "loading.html"));

  try {
    backendPort = await getFreePort();
    backendProc = startBackend(backendPort);
    backendProc.on("exit", (code) => console.log(`[backend] exited code=${code}`));
    if (backendProc.stdout) backendProc.stdout.on("data", (d) => process.stdout.write(`[backend] ${d}`));
    if (backendProc.stderr) backendProc.stderr.on("data", (d) => process.stderr.write(`[backend] ${d}`));

    await waitForBackend(backendPort);
    await win.loadURL(`http://127.0.0.1:${backendPort}/`);
  } catch (err) {
    dialog.showErrorBox("启动失败", String(err && err.message ? err.message : err));
    app.quit();
  }
}

// 单实例：再次启动则聚焦已有窗口
if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on("second-instance", () => {
    if (win) {
      if (win.isMinimized()) win.restore();
      win.focus();
    }
  });

  app.whenReady().then(createWindow);

  app.on("activate", () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
  });
}

app.on("window-all-closed", () => app.quit());
app.on("before-quit", killBackend);
app.on("quit", killBackend);
process.on("exit", killBackend);

// ---------- IPC：原生视频/音频文件选择对话框 ----------
ipcMain.handle("pick-video", async () => {
  const r = await dialog.showOpenDialog(win, {
    title: "选择视频/音频文件",
    filters: [
      {
        name: "视频/音频文件",
        extensions: [
          "mp4", "mkv", "mov", "webm", "avi", "flv", "ts", "m4v",
          "mp3", "m4a", "wav", "aac", "flac", "ogg",
        ],
      },
      { name: "所有文件", extensions: ["*"] },
    ],
    properties: ["openFile"],
  });
  return r.canceled || !r.filePaths.length ? null : r.filePaths[0];
});
