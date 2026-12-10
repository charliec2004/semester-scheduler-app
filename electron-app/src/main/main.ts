/**
 * Electron Main Process
 * Handles window lifecycle, IPC, Python solver spawning, and file system access.
 * All operations run fully locally - no network required.
 */

import { app, BrowserWindow, ipcMain, dialog, shell, Menu, nativeTheme } from 'electron';
import path from 'path';
import fs from 'fs';
import { spawn, ChildProcess } from 'child_process';
import Store from 'electron-store';
import { v4 as uuidv4 } from 'uuid';
import type {
  SolverRunConfig,
  SolverProgress,
  AppSettings,
  FlagPreset,
  HistoryEntry,
  ConfigSnapshot,
  StaffMember,
  Department,
  DepartmentData,
} from './ipc-types';
import {
  createDefaultConfigSnapshot,
  DEFAULT_FRONT_DESK_ENABLED,
  DEFAULT_SETTINGS,
  normalizeAppSettings,
  normalizeConfigSnapshot,
  normalizeDepartmentData,
} from './ipc-types';
import {
  initUpdater,
  checkForUpdates,
  downloadAndInstallUpdate,
  quitAndInstall,
  getUpdateStatus,
} from './updater';

const MAX_HISTORY_ENTRIES = 5;

// Handle EPIPE errors gracefully (occurs when pipe is closed, e.g., window closes during solver)
process.stdout?.on('error', (err: NodeJS.ErrnoException) => {
  if (err.code === 'EPIPE') return;
});
process.stderr?.on('error', (err: NodeJS.ErrnoException) => {
  if (err.code === 'EPIPE') return;
});
// Catch uncaught EPIPE exceptions from console.log when pipe is broken
process.on('uncaughtException', (err: NodeJS.ErrnoException) => {
  if (err.code === 'EPIPE') return; // Silently ignore broken pipe
  // Log and exit for other errors (can't re-throw in uncaughtException handler)
  console.error('Uncaught exception:', err);
  process.exit(1);
});

// Initialize persistent settings store
const store = new Store<{
  settings: AppSettings;
  presets: FlagPreset[];
  recentFiles: { staff?: string; dept?: string; config?: string };
  history: HistoryEntry[];
  savedStaff: StaffMember[];
  savedDepartments: DepartmentData | Department[];
  currentProject: ConfigSnapshot | null;
}>({
  defaults: {
    settings: DEFAULT_SETTINGS,
    presets: [],
    recentFiles: {},
    history: [],
    savedStaff: [],
    savedDepartments: {
      departments: [],
      frontDeskEnabled: DEFAULT_FRONT_DESK_ENABLED,
    },
    currentProject: null,
  },
});

let mainWindow: BrowserWindow | null = null;
let activeSolverProcess: ChildProcess | null = null;
let currentRunId: string | null = null;
let solverStartTime: number = 0;
let solverMaxTime: number = 180;
const canceledRunIds = new Set<string>();

const WINDOW_THEME_COLORS = {
  dark: {
    background: '#0f172a',
    titleBar: '#0f172a',
    symbols: '#94a3b8',
  },
  light: {
    background: '#f8fafc',
    titleBar: '#f8fafc',
    symbols: '#334155',
  },
} as const;

function getResolvedWindowTheme(themePreference: AppSettings['theme']): 'dark' | 'light' {
  if (themePreference === 'system') {
    return nativeTheme.shouldUseDarkColors ? 'dark' : 'light';
  }
  return themePreference === 'light' ? 'light' : 'dark';
}

function applyWindowThemePreference(themePreference: AppSettings['theme']): void {
  nativeTheme.themeSource = themePreference;

  if (!mainWindow) {
    return;
  }

  const resolvedTheme = getResolvedWindowTheme(themePreference);
  const chromeColors = WINDOW_THEME_COLORS[resolvedTheme];
  mainWindow.setBackgroundColor(chromeColors.background);

  if (process.platform === 'win32' || process.platform === 'linux') {
    mainWindow.setTitleBarOverlay({
      color: chromeColors.titleBar,
      symbolColor: chromeColors.symbols,
      height: 48,
    });
  }
}

// Get the project root (parent of electron-app)
function getProjectRoot(): string {
  if (app.isPackaged) {
    return process.resourcesPath;
  }
  // In dev: __dirname is dist/main/main, so go up 4 levels to project root
  return path.join(__dirname, '..', '..', '..', '..');
}

// Get the history storage directory
function getHistoryDir(): string {
  const dir = path.join(app.getPath('userData'), 'history');
  if (!fs.existsSync(dir)) {
    fs.mkdirSync(dir, { recursive: true });
  }
  return dir;
}

// Resolve paths for development vs production
function getResourcePath(relativePath: string): string {
  if (app.isPackaged) {
    // In packaged mode, Python files are in the 'python' subdirectory
    if (relativePath === 'main.py' || relativePath.startsWith('scheduler')) {
      return path.join(process.resourcesPath, 'python', relativePath);
    }
    // Sample files are in the 'samples' subdirectory
    if (relativePath === 'employees.csv' || relativePath === 'requirements.csv') {
      return path.join(process.resourcesPath, 'samples', relativePath);
    }
    return path.join(process.resourcesPath, relativePath);
  }
  return path.join(getProjectRoot(), relativePath);
}

function getBundledPythonPath(): string {
  return process.platform === 'win32'
    ? path.join(process.resourcesPath, 'python', 'python.exe')
    : path.join(process.resourcesPath, 'python', 'bin', 'python3');
}

function getPythonPath(): string {
  if (app.isPackaged) {
    const bundledPython = getBundledPythonPath();
    if (fs.existsSync(bundledPython)) {
      return bundledPython;
    }
    // Fall back to system Python
    console.log('Bundled Python not found, using system Python');
    return process.platform === 'win32' ? 'python' : 'python3';
  }
  const projectRoot = getProjectRoot();
  const developmentCandidates = process.platform === 'win32'
    ? [
        path.join(projectRoot, 'venv', 'Scripts', 'python.exe'),
        path.join(projectRoot, '.venv', 'Scripts', 'python.exe'),
      ]
    : [
        path.join(projectRoot, 'venv', 'bin', 'python3'),
        path.join(projectRoot, '.venv', 'bin', 'python3'),
      ];
  const virtualEnvironmentPython = developmentCandidates.find(candidate => fs.existsSync(candidate));
  if (virtualEnvironmentPython) {
    return virtualEnvironmentPython;
  }
  return process.platform === 'win32' ? 'python' : 'python3';
}

function isBundledPython(pythonPath: string): boolean {
  return app.isPackaged && pythonPath === getBundledPythonPath();
}

/**
 * Interpreter flags and environment for every Python launch.
 *
 * UTF-8 output: on Windows a piped stdout otherwise uses the ANSI code page and the
 * solver's report symbols crash it. Isolation (-E -s): the bundled interpreter must
 * ignore another Python's PYTHONHOME/PYTHONPATH and the user's site-packages.
 */
function getPythonLaunch(pythonPath: string): { flags: string[]; env: NodeJS.ProcessEnv } {
  const env: NodeJS.ProcessEnv = {
    ...process.env,
    PYTHONUNBUFFERED: '1',
    PYTHONUTF8: '1',
    PYTHONIOENCODING: 'utf-8',
  };
  const flags = isBundledPython(pythonPath) ? ['-E', '-s', '-X', 'utf8', '-u'] : [];
  return { flags, env };
}

function getPythonInstallInstructions(): string {
  if (process.platform === 'win32') {
    return 'Please install Python 3.12+ from https://python.org and ensure it is added to your PATH during installation.';
  }
  if (process.platform === 'darwin') {
    return 'Please install Python 3.12+ using: brew install python3\nOr download from https://python.org';
  }
  return 'Please install Python 3.12+ using your package manager (e.g., apt install python3) or from https://python.org';
}

function lastLines(text: string, count: number): string {
  return text.trim().split(/\r?\n/).slice(-count).join('\n');
}

// Check if Python is available and has required packages
async function checkPythonAvailability(): Promise<{ available: boolean; error?: string }> {
  const pythonPath = getPythonPath();
  const launch = getPythonLaunch(pythonPath);
  const notInstalled = `Python is not installed or not found in PATH.\n\n${getPythonInstallInstructions()}`;

  return new Promise((resolve) => {
    // First check if Python exists
    const checkProcess = spawn(pythonPath, [...launch.flags, '--version'], { env: launch.env });

    // Consume stdout/stderr to prevent buffer overflow
    checkProcess.stdout?.on('data', () => {});
    checkProcess.stderr?.on('data', () => {});

    checkProcess.on('error', (err: NodeJS.ErrnoException) => {
      resolve({
        available: false,
        error: err.code === 'ENOENT' ? notInstalled : `Failed to start Python: ${err.message}`,
      });
    });

    checkProcess.on('close', (code: number | null) => {
      if (code !== 0) {
        // 9009: the Windows "python" alias that only opens the Microsoft Store
        resolve({
          available: false,
          error: process.platform === 'win32' && code === 9009
            ? notInstalled
            : `Python check failed with exit code ${code}`,
        });
        return;
      }

      // Python exists, now check for required packages
      const checkPackages = spawn(
        pythonPath,
        [...launch.flags, '-c', 'import ortools.sat.python.cp_model; import pandas; import openpyxl; import xlsxwriter'],
        { env: launch.env },
      );

      let importError = '';
      checkPackages.stdout?.on('data', () => {});
      checkPackages.stderr?.setEncoding('utf8');
      checkPackages.stderr?.on('data', (text: string) => {
        importError += text;
      });

      checkPackages.on('close', (pkgCode: number | null) => {
        if (pkgCode === 0) {
          resolve({ available: true });
          return;
        }
        const details = lastLines(importError, 6);
        if (isBundledPython(pythonPath)) {
          const runtimeHint = process.platform === 'win32' && /DLL load failed/i.test(importError)
            ? '\n\nInstall the Microsoft Visual C++ Redistributable (x64) from https://aka.ms/vs/17/release/vc_redist.x64.exe, then try again.'
            : '\n\nReinstalling the app may fix this.';
          resolve({
            available: false,
            error: `The scheduler's bundled Python could not load its packages.${runtimeHint}${details ? `\n\nDetails:\n${details}` : ''}`,
          });
          return;
        }
        resolve({
          available: false,
          error: `Python is installed but missing required packages.\n\nPlease run:\n"${pythonPath}" -m pip install ortools pandas openpyxl xlsxwriter\n\nOr: pip install -r requirements.txt${details ? `\n\nDetails:\n${details}` : ''}`,
        });
      });

      checkPackages.on('error', (err: Error) => {
        resolve({ available: false, error: `Failed to check Python packages: ${err.message}` });
      });
    });
  });
}

function createWindow(): void {
  const isMac = process.platform === 'darwin';
  const isWin = process.platform === 'win32';
  const isLinux = process.platform === 'linux';
  const savedSettings = normalizeAppSettings(store.get('settings'));
  nativeTheme.themeSource = savedSettings.theme;
  const initialWindowTheme = getResolvedWindowTheme(savedSettings.theme);
  const chromeColors = WINDOW_THEME_COLORS[initialWindowTheme];
  
  const windowOptions: Electron.BrowserWindowConstructorOptions = {
    width: 1400,
    height: 900,
    minWidth: 1000,
    minHeight: 700,
    title: 'Semester Scheduler',
    backgroundColor: chromeColors.background,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  };

  // macOS: hidden title bar with traffic lights
  if (isMac) {
    windowOptions.titleBarStyle = 'hiddenInset';
    windowOptions.trafficLightPosition = { x: 16, y: 18 };
  }
  
  // Windows/Linux: use titleBarOverlay for native window controls
  if (isWin || isLinux) {
    windowOptions.titleBarStyle = 'hidden';
    windowOptions.titleBarOverlay = {
      color: chromeColors.titleBar,
      symbolColor: chromeColors.symbols,
      height: 48,
    };
  }

  mainWindow = new BrowserWindow(windowOptions);

  // Load the renderer
  const rendererDevUrl = process.env.ELECTRON_RENDERER_URL || process.env.VITE_DEV_SERVER_URL;
  if (rendererDevUrl) {
    mainWindow.loadURL(rendererDevUrl);
    // DevTools can be opened manually with Cmd+Option+I (Mac) or Ctrl+Shift+I (Windows/Linux)
    // mainWindow.webContents.openDevTools();
  } else {
    mainWindow.loadFile(path.join(__dirname, '..', '..', 'renderer', 'index.html'));
  }

  mainWindow.on('closed', () => {
    mainWindow = null;
    if (activeSolverProcess) {
      activeSolverProcess.kill();
      activeSolverProcess = null;
    }
  });

  initUpdater(mainWindow);
}

app.whenReady().then(() => {
  // Set app name for dock/taskbar (especially needed in dev mode)
  app.setName('Scheduler');
  
  createWindow();
  registerIpcHandlers();
  cleanupOldHistory();
  createApplicationMenu();

  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) {
      createWindow();
    }
  });
});

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') {
    app.quit();
  }
});

// Clean up old history entries beyond MAX_HISTORY_ENTRIES
function cleanupOldHistory(): void {
  const history = store.get('history');
  if (history.length > MAX_HISTORY_ENTRIES) {
    const toRemove = history.slice(MAX_HISTORY_ENTRIES);
    for (const entry of toRemove) {
      deleteHistoryFiles(entry.id);
    }
    store.set('history', history.slice(0, MAX_HISTORY_ENTRIES));
  }
}

// Delete files associated with a history entry
function deleteHistoryFiles(historyId: string): void {
  const historyDir = getHistoryDir();
  const entryDir = path.join(historyDir, historyId);
  if (fs.existsSync(entryDir)) {
    fs.rmSync(entryDir, { recursive: true, force: true });
  }
}

// Save a new history entry
function saveHistoryEntry(entry: HistoryEntry, config: ConfigSnapshot): void {
  const historyDir = getHistoryDir();
  const entryDir = path.join(historyDir, entry.id);
  fs.mkdirSync(entryDir, { recursive: true });
  
  // Save config snapshot
  fs.writeFileSync(
    path.join(entryDir, 'config.json'),
    JSON.stringify(normalizeConfigSnapshot(config), null, 2)
  );
  
  // Add to history
  const history = store.get('history');
  history.unshift(entry);
  
  // Keep only last MAX_HISTORY_ENTRIES
  if (history.length > MAX_HISTORY_ENTRIES) {
    const toRemove = history.slice(MAX_HISTORY_ENTRIES);
    for (const old of toRemove) {
      deleteHistoryFiles(old.id);
    }
    store.set('history', history.slice(0, MAX_HISTORY_ENTRIES));
  } else {
    store.set('history', history);
  }
}

function saveCurrentProject(config: ConfigSnapshot): void {
  const normalized = normalizeConfigSnapshot(config);
  store.set('currentProject', normalized);
  store.set('savedStaff', normalized.staff);
  store.set('savedDepartments', {
    departments: normalized.departments,
    frontDeskEnabled: normalized.frontDeskEnabled,
  });
}

function mergeCurrentProject(partial: Partial<ConfigSnapshot>): ConfigSnapshot {
  const current = getCurrentProject();
  const next = normalizeConfigSnapshot({
    ...current,
    ...partial,
  });
  saveCurrentProject(next);
  return next;
}

function buildLegacyCurrentProject(): ConfigSnapshot {
  const savedStaff = store.get('savedStaff');
  const savedDepartments = normalizeDepartmentData(store.get('savedDepartments'));

  return normalizeConfigSnapshot({
    staff: savedStaff,
    departments: savedDepartments.departments,
    frontDeskEnabled: savedDepartments.frontDeskEnabled,
  });
}

function getCurrentProject(): ConfigSnapshot {
  const storedProject = store.get('currentProject');
  if (storedProject) {
    const normalized = normalizeConfigSnapshot(storedProject);
    store.set('currentProject', normalized);
    return normalized;
  }

  const migrated = buildLegacyCurrentProject();
  saveCurrentProject(migrated);
  return migrated;
}

function updateHistoryEntryName(historyId: string, name: string): HistoryEntry | null {
  const trimmed = name.trim();
  const history = store.get('history');
  const nextHistory = history.map((entry) =>
    entry.id === historyId
      ? {
          ...entry,
          name: trimmed || undefined,
        }
      : entry,
  );
  const updatedEntry = nextHistory.find((entry) => entry.id === historyId) ?? null;
  if (!updatedEntry) {
    return null;
  }
  store.set('history', nextHistory);
  return updatedEntry;
}

// ---------------------------------------------------------------------------
// IPC Handlers
// ---------------------------------------------------------------------------

function registerIpcHandlers(): void {
  // File operations
  ipcMain.handle('files:openCsv', async (_event, kind: 'staff' | 'dept') => {
    const result = await dialog.showOpenDialog(mainWindow!, {
      title: kind === 'staff' ? 'Select Staff CSV' : 'Select Department CSV',
      filters: [{ name: 'CSV Files', extensions: ['csv'] }],
      properties: ['openFile'],
    });

    if (result.canceled || result.filePaths.length === 0) {
      return { canceled: true };
    }

    const filePath = result.filePaths[0];
    const content = fs.readFileSync(filePath, 'utf-8');
    store.set(`recentFiles.${kind}`, filePath);
    return { path: filePath, content, canceled: false };
  });

  ipcMain.handle('files:openConfig', async () => {
    const result = await dialog.showOpenDialog(mainWindow!, {
      title: 'Open Project Configuration',
      filters: [{ name: 'JSON Files', extensions: ['json'] }],
      properties: ['openFile'],
    });

    if (result.canceled || result.filePaths.length === 0) {
      return { canceled: true };
    }

    const filePath = result.filePaths[0];
    const content = fs.readFileSync(filePath, 'utf-8');
    store.set('recentFiles', { ...store.get('recentFiles'), config: filePath });
    return { path: filePath, content, canceled: false };
  });

  ipcMain.handle('files:saveCsvToTemp', async (_event, { content, filename }: { content: string; filename: string }) => {
    const tempDir = path.join(app.getPath('temp'), 'scheduler-temp');
    fs.mkdirSync(tempDir, { recursive: true });
    const filePath = path.join(tempDir, filename);
    fs.writeFileSync(filePath, content, 'utf-8');
    return { path: filePath };
  });

  ipcMain.handle('files:saveCsv', async (_event, { kind, content }: { kind: 'staff' | 'dept'; content: string }) => {
    const defaultName = kind === 'staff' ? 'employees.csv' : 'departments.csv';
    
    const result = await dialog.showSaveDialog(mainWindow!, {
      title: `Save ${kind === 'staff' ? 'Staff' : 'Department'} CSV`,
      defaultPath: defaultName,
      filters: [{ name: 'CSV Files', extensions: ['csv'] }],
    });

    if (result.canceled || !result.filePath) {
      return { canceled: true };
    }

    fs.writeFileSync(result.filePath, content, 'utf-8');
    return { path: result.filePath, canceled: false };
  });

  ipcMain.handle('files:saveConfig', async (_event, { content }: { content: string }) => {
    const result = await dialog.showSaveDialog(mainWindow!, {
      title: 'Export Project Configuration',
      defaultPath: 'semester-scheduler-config.json',
      filters: [{ name: 'JSON Files', extensions: ['json'] }],
    });

    if (result.canceled || !result.filePath) {
      return { canceled: true };
    }

    fs.writeFileSync(result.filePath, content, 'utf-8');
    return { path: result.filePath, canceled: false };
  });

  ipcMain.handle('files:downloadSample', async (_event, kind: 'staff' | 'dept') => {
    const sampleName = kind === 'staff' ? 'employees.csv' : 'requirements.csv';
    const samplePath = getResourcePath(sampleName);

    const result = await dialog.showSaveDialog(mainWindow!, {
      title: `Save Sample ${kind === 'staff' ? 'Staff' : 'Department'} CSV`,
      defaultPath: sampleName,
      filters: [{ name: 'CSV Files', extensions: ['csv'] }],
    });

    if (result.canceled || !result.filePath) {
      return { canceled: true };
    }

    fs.copyFileSync(samplePath, result.filePath);
    return { path: result.filePath, canceled: false };
  });

  ipcMain.handle('files:readFile', async (_event, filePath: string) => {
    try {
      const content = fs.readFileSync(filePath, 'utf-8');
      return { content, error: null };
    } catch (err) {
      return { content: null, error: (err as Error).message };
    }
  });

  // Save output file with user-chosen location
  ipcMain.handle('files:saveOutputAs', async (_event, { sourcePath, defaultName }: { sourcePath: string; defaultName: string }) => {
    const result = await dialog.showSaveDialog(mainWindow!, {
      title: 'Save Schedule',
      defaultPath: defaultName,
      filters: [{ name: 'Excel Workbook', extensions: ['xlsx'] }],
    });

    if (result.canceled || !result.filePath) {
      return { canceled: true };
    }

    fs.copyFileSync(sourcePath, result.filePath);
    return { path: result.filePath, canceled: false };
  });

  ipcMain.handle('files:openInExplorer', async (_event, filePath: string) => {
    shell.showItemInFolder(filePath);
  });

  // Settings
  ipcMain.handle('settings:load', () => {
    const stored = store.get('settings') as Partial<AppSettings>;
    const normalized = normalizeAppSettings(stored);
    store.set('settings', normalized);
    return normalized;
  });

  ipcMain.handle('settings:save', (_event, settings: AppSettings) => {
    const normalized = normalizeAppSettings(settings);
    store.set('settings', normalized);
    applyWindowThemePreference(normalized.theme);
    return { success: true };
  });

  ipcMain.handle('settings:reset', () => {
    store.reset('settings');
    const resetSettings = store.get('settings');
    applyWindowThemePreference(resetSettings.theme);
    return resetSettings;
  });

  // Staff & Department Data Persistence
  ipcMain.handle('data:loadStaff', () => {
    return store.get('savedStaff');
  });

  ipcMain.handle('data:saveStaff', (_event, staff: StaffMember[]) => {
    store.set('savedStaff', staff);
    mergeCurrentProject({ staff });
    return { success: true };
  });

  ipcMain.handle('data:loadDepartments', () => {
    return normalizeDepartmentData(store.get('savedDepartments'));
  });

  ipcMain.handle('data:saveDepartments', (_event, data: DepartmentData) => {
    const normalized = normalizeDepartmentData(data);
    store.set('savedDepartments', normalized);
    mergeCurrentProject({
      departments: normalized.departments,
      frontDeskEnabled: normalized.frontDeskEnabled,
    });
    return { success: true };
  });

  ipcMain.handle('data:clearAll', () => {
    store.set('savedStaff', []);
    store.set('savedDepartments', {
      departments: [],
      frontDeskEnabled: DEFAULT_FRONT_DESK_ENABLED,
    });
    store.set('presets', []);
    store.set('recentFiles', {});
    store.set('currentProject', createDefaultConfigSnapshot());
    return { success: true };
  });

  // Presets
  ipcMain.handle('presets:list', () => {
    return store.get('presets');
  });

  ipcMain.handle('presets:save', (_event, preset: FlagPreset) => {
    const presets = store.get('presets');
    const existingIndex = presets.findIndex((p: FlagPreset) => p.id === preset.id);
    if (existingIndex >= 0) {
      presets[existingIndex] = preset;
    } else {
      presets.push({ ...preset, id: preset.id || uuidv4() });
    }
    store.set('presets', presets);
    return { success: true };
  });

  ipcMain.handle('presets:delete', (_event, presetId: string) => {
    const presets = store.get('presets').filter((p: FlagPreset) => p.id !== presetId);
    store.set('presets', presets);
    return { success: true };
  });

  // History
  ipcMain.handle('history:list', () => {
    return store.get('history');
  });

  ipcMain.handle('history:getConfig', async (_event, historyId: string) => {
    const historyDir = getHistoryDir();
    const configPath = path.join(historyDir, historyId, 'config.json');
    
    if (!fs.existsSync(configPath)) {
      return { config: null, error: 'Config not found' };
    }
    
    const content = fs.readFileSync(configPath, 'utf-8');
    return { config: normalizeConfigSnapshot(JSON.parse(content) as ConfigSnapshot), error: null };
  });

  ipcMain.handle('project:loadCurrent', () => {
    return getCurrentProject();
  });

  ipcMain.handle('project:saveCurrent', (_event, config: ConfigSnapshot) => {
    saveCurrentProject(config);
    return { success: true };
  });

  ipcMain.handle('history:delete', async (_event, historyId: string) => {
    deleteHistoryFiles(historyId);
    const history = store.get('history').filter((h: HistoryEntry) => h.id !== historyId);
    store.set('history', history);
    return { success: true };
  });

  ipcMain.handle('history:updateName', async (_event, { historyId, name }: { historyId: string; name: string }) => {
    const entry = updateHistoryEntryName(historyId, name);
    return { success: entry !== null, entry };
  });

  ipcMain.handle('history:getOutputPath', async (_event, { historyId, type }: { historyId: string; type: 'xlsx' | 'xlsxFormatted' }) => {
    const historyDir = getHistoryDir();
    const filename = type === 'xlsxFormatted' ? 'schedule-formatted.xlsx' : 'schedule.xlsx';
    const filePath = path.join(historyDir, historyId, filename);
    
    if (!fs.existsSync(filePath)) {
      return { path: null, exists: false };
    }
    
    return { path: filePath, exists: true };
  });

  // Solver
  ipcMain.handle('solver:run', async (_event, { config, snapshot }: { config: SolverRunConfig; snapshot: ConfigSnapshot }) => {
    if (activeSolverProcess) {
      return { error: 'A solver is already running', runId: null };
    }

    // Check Python availability before attempting to run
    const pythonCheck = await checkPythonAvailability();
    if (!pythonCheck.available) {
      return { error: pythonCheck.error || 'Python is not available', runId: null };
    }

    const runId = uuidv4();
    canceledRunIds.delete(runId);
    currentRunId = runId;
    solverStartTime = Date.now();
    solverMaxTime = config.maxSolveSeconds || 180;

    // Build command-line arguments
    const args = buildSolverArgs(config);
    const pythonPath = getPythonPath();
    const mainScript = getResourcePath('main.py');

    // Create history directory for outputs
    const historyDir = getHistoryDir();
    const outputDir = path.join(historyDir, runId);
    fs.mkdirSync(outputDir, { recursive: true });

    const outputPath = path.join(outputDir, 'schedule.xlsx');
    args.push('--output', outputPath);
    args.push('--progress');

    console.log('Running solver:', pythonPath, [mainScript, ...args].join(' '));

    const launch = getPythonLaunch(pythonPath);
    activeSolverProcess = spawn(pythonPath, [...launch.flags, mainScript, ...args], {
      cwd: path.dirname(mainScript),
      env: launch.env,
    });
    // Decode as UTF-8 across chunk boundaries so multi-byte symbols are never split
    activeSolverProcess.stdout?.setEncoding('utf8');
    activeSolverProcess.stderr?.setEncoding('utf8');

    // Send periodic progress updates based on elapsed time
    const progressInterval = setInterval(() => {
      if (!activeSolverProcess) {
        clearInterval(progressInterval);
        return;
      }
      const elapsed = (Date.now() - solverStartTime) / 1000;
      const estimatedPercent = Math.min(95, (elapsed / solverMaxTime) * 100);
      mainWindow?.webContents.send('solver:progress', {
        runId,
        percent: estimatedPercent,
        elapsed,
        maxTime: solverMaxTime,
      } as SolverProgress);
    }, 500);

    activeSolverProcess.stdout?.on('data', (text: string) => {
      mainWindow?.webContents.send('solver:log', { runId, text, type: 'stdout' });
    });

    activeSolverProcess.stderr?.on('data', (text: string) => {
      mainWindow?.webContents.send('solver:log', { runId, text, type: 'stderr' });
    });

    activeSolverProcess.on('close', (code: number | null) => {
      clearInterval(progressInterval);
      const elapsed = (Date.now() - solverStartTime) / 1000;
      const wasCanceled = canceledRunIds.has(runId);
      canceledRunIds.delete(runId);
      
      if (wasCanceled) {
        deleteHistoryFiles(runId);
        mainWindow?.webContents.send('solver:done', {
          runId,
          success: false,
          error: 'Schedule generation was cancelled.',
          errorType: 'cancelled',
          elapsed,
          frontDeskEnabled: snapshot.frontDeskEnabled,
        });
      } else if (code === 0) {
        // Success - check for output files
        const outputs: { xlsx?: string; xlsxFormatted?: string } = {};
        if (fs.existsSync(outputPath)) {
          outputs.xlsx = outputPath;
        }
        const formattedPath = outputPath.replace('.xlsx', '-formatted.xlsx');
        if (fs.existsSync(formattedPath)) {
          outputs.xlsxFormatted = formattedPath;
        }

        // Save history entry
        const historyEntry: HistoryEntry = {
          id: runId,
          timestamp: new Date().toISOString(),
          employeeCount: snapshot.staff.length,
          departmentCount: snapshot.departments.length,
          hasXlsx: !!outputs.xlsx,
          hasFormattedXlsx: !!outputs.xlsxFormatted,
          elapsed,
        };
        saveHistoryEntry(historyEntry, snapshot);

        mainWindow?.webContents.send('solver:done', {
          runId,
          success: true,
          outputs,
          elapsed,
          frontDeskEnabled: snapshot.frontDeskEnabled,
        });
      } else {
        // Clean up failed run directory
        deleteHistoryFiles(runId);
        
        // Exit code 2 = no solution found (INFEASIBLE), distinct from 1 = exception
        const isNoSolution = code === 2;
        
        mainWindow?.webContents.send('solver:done', {
          runId,
          success: false,
          error: isNoSolution
            ? 'Could not create a valid schedule with the current settings. Check the suggestions below.'
            : `Solver encountered an unexpected error (code ${code}). Check the logs for details.`,
          errorType: isNoSolution ? 'no_solution' : 'error',
          elapsed,
          frontDeskEnabled: snapshot.frontDeskEnabled,
        });
      }

      activeSolverProcess = null;
      currentRunId = null;
    });

    activeSolverProcess.on('error', (err: Error) => {
      clearInterval(progressInterval);
      deleteHistoryFiles(runId);
      canceledRunIds.delete(runId);
      
      mainWindow?.webContents.send('solver:error', {
        runId,
        error: err.message,
      });
      activeSolverProcess = null;
      currentRunId = null;
    });

    return { runId, error: null };
  });

  ipcMain.handle('solver:cancel', () => {
    if (activeSolverProcess && currentRunId) {
      canceledRunIds.add(currentRunId);
      activeSolverProcess.kill('SIGTERM');
      const runId = currentRunId;
      if (runId) {
        deleteHistoryFiles(runId);
      }
      return { canceled: true, runId };
    }
    return { canceled: false, runId: null };
  });

  ipcMain.handle('solver:isRunning', () => {
    return { running: activeSolverProcess !== null, runId: currentRunId };
  });

  ipcMain.handle('solver:checkPython', async () => {
    return checkPythonAvailability();
  });

  // App info
  ipcMain.handle('app:getVersion', () => {
    return app.getVersion();
  });

  ipcMain.handle('app:getPaths', () => {
    return {
      userData: app.getPath('userData'),
      temp: app.getPath('temp'),
      logs: app.getPath('logs'),
      history: getHistoryDir(),
    };
  });

  // ---------------------------------------------------------------------------
  // Updater
  // ---------------------------------------------------------------------------
  ipcMain.handle('updater:checkForUpdates', async () => {
    return checkForUpdates();
  });

  ipcMain.handle('updater:downloadAndInstall', async () => {
    await downloadAndInstallUpdate();
    return { success: true };
  });

  ipcMain.handle('updater:quitAndInstall', () => {
    quitAndInstall();
  });

  ipcMain.handle('updater:getStatus', () => {
    return getUpdateStatus();
  });
}

// ---------------------------------------------------------------------------
// Application Menu
// ---------------------------------------------------------------------------

function createApplicationMenu(): void {
  const isMac = process.platform === 'darwin';

  const template: Electron.MenuItemConstructorOptions[] = [
    // App menu (macOS only)
    ...(isMac ? [{
      label: app.name,
      submenu: [
        { role: 'about' as const },
        { type: 'separator' as const },
        {
          label: 'Check for Updates...',
          click: () => triggerUpdateCheck(),
        },
        { type: 'separator' as const },
        { role: 'services' as const },
        { type: 'separator' as const },
        { role: 'hide' as const },
        { role: 'hideOthers' as const },
        { role: 'unhide' as const },
        { type: 'separator' as const },
        { role: 'quit' as const },
      ],
    }] : []),

    // Edit menu
    {
      label: 'Edit',
      submenu: [
        { role: 'undo' },
        { role: 'redo' },
        { type: 'separator' },
        { role: 'cut' },
        { role: 'copy' },
        { role: 'paste' },
        ...(isMac ? [
          { role: 'pasteAndMatchStyle' as const },
          { role: 'delete' as const },
          { role: 'selectAll' as const },
        ] : [
          { role: 'delete' as const },
          { type: 'separator' as const },
          { role: 'selectAll' as const },
        ]),
      ],
    },

    // View menu
    {
      label: 'View',
      submenu: [
        { role: 'reload' },
        { role: 'forceReload' },
        { role: 'toggleDevTools' },
        { type: 'separator' },
        { role: 'resetZoom' },
        { role: 'zoomIn' },
        { role: 'zoomOut' },
        { type: 'separator' },
        { role: 'togglefullscreen' },
      ],
    },

    // Window menu
    {
      label: 'Window',
      submenu: [
        { role: 'minimize' },
        { role: 'zoom' },
        ...(isMac ? [
          { type: 'separator' as const },
          { role: 'front' as const },
          { type: 'separator' as const },
          { role: 'window' as const },
        ] : [
          { role: 'close' as const },
        ]),
      ],
    },

    // Help menu
    {
      role: 'help',
      submenu: [
        {
          label: 'Learn More',
          click: async () => {
            await shell.openExternal('https://charliec2004.github.io/semester-scheduler-app/');
          },
        },
        {
          label: 'View on GitHub',
          click: async () => {
            await shell.openExternal('https://github.com/charliec2004/semester-scheduler-app');
          },
        },
        ...(!isMac ? [
          { type: 'separator' as const },
          {
            label: 'Check for Updates...',
            click: () => triggerUpdateCheck(),
          },
        ] : []),
      ],
    },
  ];

  const menu = Menu.buildFromTemplate(template);
  Menu.setApplicationMenu(menu);
}

/**
 * Trigger update check from menu and show appropriate dialog
 */
async function triggerUpdateCheck(): Promise<void> {
  const status = await checkForUpdates();

  if (status.state === 'available') {
    const result = await dialog.showMessageBox(mainWindow!, {
      type: 'info',
      title: 'Update Available',
      message: `Version ${status.version} is available`,
      detail: status.releaseNotes || 'A new version of Scheduler is available. Would you like to download it now?',
      buttons: ['Download', 'Later'],
      defaultId: 0,
      cancelId: 1,
    });

    if (result.response === 0) {
      await downloadAndInstallUpdate();
    }
  } else if (status.state === 'not-available') {
    dialog.showMessageBox(mainWindow!, {
      type: 'info',
      title: 'No Updates Available',
      message: 'You are running the latest version',
      detail: `Current version: ${app.getVersion()}`,
      buttons: ['OK'],
    });
  } else if (status.state === 'error') {
    dialog.showErrorBox('Update Check Failed', status.message);
  }
}

function buildSolverArgs(config: SolverRunConfig): string[] {
  const args: string[] = [config.staffPath, config.deptPath];

  if (config.frontDeskEnabled === false) {
    args.push('--no-front-desk');
  }

  if (config.maxSolveSeconds) {
    args.push('--max-solve-seconds', config.maxSolveSeconds.toString());
  }

  for (const [emp, mult] of Object.entries(config.favoredEmployees || {})) {
    args.push('--favor', mult !== 1.0 ? `${emp}:${mult}` : emp);
  }

  for (const training of config.trainingPairs || []) {
    args.push('--training', `${training.department},${training.trainee1},${training.trainee2}`);
  }

  for (const [dept, mult] of Object.entries(config.favoredDepartments || {})) {
    args.push('--favor-dept', mult !== 1.0 ? `${dept}:${mult}` : dept);
  }

  for (const [dept, mult] of Object.entries(config.favoredFrontDeskDepts || {})) {
    args.push('--favor-frontdesk-dept', mult !== 1.0 ? `${dept}:${mult}` : dept);
  }

  for (const fed of config.favoredEmployeeDepts || []) {
    const mult = fed.multiplier ?? 1.0;
    args.push('--favor-employee-dept', mult !== 1.0 
      ? `${fed.employee},${fed.department}:${mult}` 
      : `${fed.employee},${fed.department}`);
  }

  for (const ts of config.timesets || []) {
    args.push('--timeset', ts.employee, ts.day, ts.department, ts.startTime, ts.endTime);
  }

  for (const pref of config.shiftTimePreferences || []) {
    args.push('--shift-pref', `${pref.employee},${pref.day},${pref.preference}`);
  }

  for (const eq of config.equalityConstraints || []) {
    args.push('--equality', `${eq.department},${eq.employee1},${eq.employee2}`);
  }

  // Experimental: minimum department block enforcement
  if (config.enforceMinDeptBlock === false) {
    args.push('--no-enforce-min-dept-block');
  }
  if (config.enforceFavoredTwoHourMinimum === false) {
    args.push('--no-enforce-favored-two-hour-minimum');
  }

  // Settings overrides
  if (config.minSlots !== undefined) {
    args.push('--min-slots', config.minSlots.toString());
  }
  if (config.maxSlots !== undefined) {
    args.push('--max-slots', config.maxSlots.toString());
  }
  if (config.frontDeskCoverageWeight !== undefined) {
    args.push('--front-desk-weight', config.frontDeskCoverageWeight.toString());
  }
  if (config.departmentTargetWeight !== undefined) {
    args.push('--dept-target-weight', config.departmentTargetWeight.toString());
  }
  if (config.officeCoverageWeight !== undefined) {
    args.push('--office-coverage-weight', config.officeCoverageWeight.toString());
  }
  if (config.singleCoverageWeight !== undefined) {
    args.push('--single-coverage-weight', config.singleCoverageWeight.toString());
  }
  if (config.targetAdherenceWeight !== undefined) {
    args.push('--target-adherence-weight', config.targetAdherenceWeight.toString());
  }
  if (config.collaborativeHoursWeight !== undefined) {
    args.push('--collab-weight', config.collaborativeHoursWeight.toString());
  }
  if (config.departmentSpreadWeight !== undefined) {
    args.push('--department-spread-weight', config.departmentSpreadWeight.toString());
  }
  if (config.departmentDayCoverageWeight !== undefined) {
    args.push('--department-day-coverage-weight', config.departmentDayCoverageWeight.toString());
  }
  if (config.shiftLengthWeight !== undefined) {
    args.push('--shift-length-weight', config.shiftLengthWeight.toString());
  }
  if (config.shiftTimePreferenceWeight !== undefined) {
    args.push('--shift-time-pref-weight', config.shiftTimePreferenceWeight.toString());
  }
  if (config.favoredEmployeeDeptWeight !== undefined) {
    args.push('--favor-emp-dept-weight', config.favoredEmployeeDeptWeight.toString());
  }
  if (config.underclassmenFrontDeskWeight !== undefined) {
    args.push('--underclassmen-front-desk-weight', config.underclassmenFrontDeskWeight.toString());
  }
  if (config.departmentTotalWeight !== undefined) {
    args.push('--department-total-weight', config.departmentTotalWeight.toString());
  }
  if (config.equalityConstraintWeight !== undefined) {
    args.push('--equality-weight', config.equalityConstraintWeight.toString());
  }
  if (config.departmentHourThreshold !== undefined) {
    args.push('--dept-hour-threshold', config.departmentHourThreshold.toString());
  }
  if (config.targetHardDeltaHours !== undefined) {
    args.push('--target-hard-delta', config.targetHardDeltaHours.toString());
  }
  if (config.weeklyHourCap !== undefined) {
    args.push('--weekly-hour-cap', config.weeklyHourCap.toString());
  }
  if (config.favoredStudentDailyMaxHours !== undefined) {
    args.push('--favored-student-daily-max-hours', config.favoredStudentDailyMaxHours.toString());
  }
  if (config.favoredStudentMinShiftHours !== undefined) {
    args.push('--favored-student-min-shift-hours', config.favoredStudentMinShiftHours.toString());
  }
  if (config.favoredStudentTargetPriority !== undefined) {
    args.push('--favored-student-target-priority', config.favoredStudentTargetPriority.toString());
  }
  if (config.favoredStudentFillBonus !== undefined) {
    args.push('--favored-student-fill-bonus', config.favoredStudentFillBonus.toString());
  }
  if (config.travelBufferMinutes !== undefined) {
    args.push('--travel-buffer-minutes', config.travelBufferMinutes.toString());
  }
  if (config.defaultWeeklyMaxHours !== undefined) {
    args.push('--default-weekly-max-hours', config.defaultWeeklyMaxHours.toString());
  }
  if (config.defaultTargetHours !== undefined) {
    args.push('--default-target-hours', config.defaultTargetHours.toString());
  }
  if (config.trainingMinHours !== undefined) {
    args.push('--training-min-hours', config.trainingMinHours.toString());
  }
  if (config.trainingOverlapTargetPercent !== undefined) {
    args.push('--training-overlap-target-percent', config.trainingOverlapTargetPercent.toString());
  }
  if (config.trainingOverlapWeight !== undefined) {
    args.push('--training-overlap-weight', config.trainingOverlapWeight.toString());
  }
  if (config.trainingOverlapBonus !== undefined) {
    args.push('--training-overlap-bonus', config.trainingOverlapBonus.toString());
  }
  if (config.collaborationMinCareerEducationHours !== undefined) {
    args.push('--collab-min-career-education-hours', config.collaborationMinCareerEducationHours.toString());
  }
  if (config.collaborationMinMarketingHours !== undefined) {
    args.push('--collab-min-marketing-hours', config.collaborationMinMarketingHours.toString());
  }
  if (config.collaborationMinEmployerEngagementHours !== undefined) {
    args.push('--collab-min-employer-engagement-hours', config.collaborationMinEmployerEngagementHours.toString());
  }
  if (config.collaborationMinEventsHours !== undefined) {
    args.push('--collab-min-events-hours', config.collaborationMinEventsHours.toString());
  }
  if (config.collaborationMinDataSystemsHours !== undefined) {
    args.push('--collab-min-data-systems-hours', config.collaborationMinDataSystemsHours.toString());
  }
  if (config.favoredDepartmentTargetMultiplier !== undefined) {
    args.push('--favored-dept-target-multiplier', config.favoredDepartmentTargetMultiplier.toString());
  }
  if (config.favoredDepartmentFocusedBonus !== undefined) {
    args.push('--favored-dept-focused-bonus', config.favoredDepartmentFocusedBonus.toString());
  }
  if (config.favoredDepartmentDualPenalty !== undefined) {
    args.push('--favored-dept-dual-penalty', config.favoredDepartmentDualPenalty.toString());
  }
  if (config.favoredFrontDeskDeptBonus !== undefined) {
    args.push('--favored-frontdesk-dept-bonus', config.favoredFrontDeskDeptBonus.toString());
  }
  if (config.timesetBonusWeight !== undefined) {
    args.push('--timeset-bonus-weight', config.timesetBonusWeight.toString());
  }
  if (config.departmentScarcityWeight !== undefined) {
    args.push('--department-scarcity-weight', config.departmentScarcityWeight.toString());
  }
  if (config.largeDeviationThresholdHours !== undefined) {
    args.push('--large-deviation-threshold-hours', config.largeDeviationThresholdHours.toString());
  }
  if (config.employeeLargeDeviationPenalty !== undefined) {
    args.push('--employee-large-deviation-penalty', config.employeeLargeDeviationPenalty.toString());
  }
  if (config.departmentLargeDeviationPenalty !== undefined) {
    args.push('--department-large-deviation-penalty', config.departmentLargeDeviationPenalty.toString());
  }
  if (config.year1TargetMultiplier !== undefined) {
    args.push('--year1-target-multiplier', config.year1TargetMultiplier.toString());
  }
  if (config.year2TargetMultiplier !== undefined) {
    args.push('--year2-target-multiplier', config.year2TargetMultiplier.toString());
  }
  if (config.year3TargetMultiplier !== undefined) {
    args.push('--year3-target-multiplier', config.year3TargetMultiplier.toString());
  }
  if (config.year4TargetMultiplier !== undefined) {
    args.push('--year4-target-multiplier', config.year4TargetMultiplier.toString());
  }

  return args;
}
