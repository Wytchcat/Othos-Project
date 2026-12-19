// WorkerApp.cs: the taskbar app of each Othos CPU worker, built twice:
//   Firestarter.exe (site work, worker.py)      build-firestarter.ps1
//   Smithy.exe      (coding, smithy.py)         build-smithy.ps1 (compiled with /define:SMITHY)
// Opening it starts the worker (hidden). Closing its window (X, or right-click the
// taskbar button -> Close window) stops it. It runs on its own, independently of
// the Othos app and of the other worker. The window shows what the worker is doing,
// has the model switcher (applies from the next task), Get models and the work log;
// the Smithy's also has Code chat (Othos's typed code chat, http://127.0.0.1:3000/code);
// Firestarter's also has the Site row (Joomla / WordPress, Site setup), ZOO items and WordPress drafts
// (sends a finished article to WordPress as a draft, only when you press Send), and Check my PC
// (asked once on its first start: reads the PC's specs locally, advises worker.json settings).
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net.Sockets;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;

#if !SMITHY
// The worker ends when its window ends, however the window ends. Closing the window already stops it (OnFormClosing), but
// a window Windows closes for freezing (Dec 14 2026) or one that is killed never gets there: its worker stayed running,
// held logs\worker.log, and the next window said "Worker stopped". The job's handle is held by this process only, so
// Windows closes it when the process goes, and that ends everything in the job. Breakaway is allowed for the one thing
// that must outlive Firestarter: the shared Ollama voice Othos uses (worker_backend.py).
static class WorkerJob
{
    [System.Runtime.InteropServices.StructLayout(System.Runtime.InteropServices.LayoutKind.Sequential)]
    struct Basic { public long ProcessTime, JobTime; public uint Flags; public UIntPtr MinSet, MaxSet; public uint Active; public UIntPtr Affinity; public uint Priority, Scheduling; }
    [System.Runtime.InteropServices.StructLayout(System.Runtime.InteropServices.LayoutKind.Sequential)]
    struct Extended { public Basic Basic; public ulong ReadOps, WriteOps, OtherOps, ReadBytes, WriteBytes, OtherBytes; public UIntPtr ProcessMemory, JobMemory, PeakProcess, PeakJob; }
    [System.Runtime.InteropServices.DllImport("kernel32.dll", CharSet = System.Runtime.InteropServices.CharSet.Unicode)]
    static extern IntPtr CreateJobObject(IntPtr security, string name);
    [System.Runtime.InteropServices.DllImport("kernel32.dll")]
    static extern bool SetInformationJobObject(IntPtr job, int kind, ref Extended info, uint length);
    [System.Runtime.InteropServices.DllImport("kernel32.dll")]
    static extern bool AssignProcessToJobObject(IntPtr job, IntPtr process);

    static IntPtr job;      // never closed by us: that is the point

    // False if Windows wouldn't do it; the worker then runs as before.
    public static bool Add(Process p)
    {
        try
        {
            if (job == IntPtr.Zero)
            {
                IntPtr made = CreateJobObject(IntPtr.Zero, null);
                var info = new Extended();
                info.Basic.Flags = 0x2000 | 0x0800;      // KILL_ON_JOB_CLOSE | BREAKAWAY_OK
                if (made == IntPtr.Zero || !SetInformationJobObject(made, 9, ref info, (uint)System.Runtime.InteropServices.Marshal.SizeOf(info))) return false;
                job = made;
            }
            return AssignProcessToJobObject(job, p.Handle);
        }
        catch { return false; }
    }
}
#endif

static class FirestarterApp
{
#if SMITHY
    public const string Name = "The Smithy", Title = "T H E   S M I T H Y", Sub = "Othos coding worker",
        Script = "smithy.py", Config = "smithy.json", LogName = "smithy", WorkLog = "Smithy.md",
        MutexName = @"Local\OthosSmithy", Status = @"state\smithy-status.json";
    public static readonly Color Accent = Color.FromArgb(120, 170, 220);          // steel blue
    public static readonly string[][] Tiers = { new[] { "Coding model", "code" } };
#else
    public const string Name = "Firestarter", Title = "F I R E S T A R T E R", Sub = "Othos site-work worker",
        Script = "worker.py", Config = "worker.json", LogName = "worker", WorkLog = "Firestarter.md",
        MutexName = @"Local\OthosFirestarter", Status = @"state\worker-status.json";
    public static readonly Color Accent = Color.FromArgb(255, 140, 60);           // ember orange
    public static readonly string[][] Tiers = { new[] { "Everyday model", "everyday" }, new[] { "Hard model", "hard" } };
#endif
    public static readonly string AgentDir = FindAgentDir();

    // The Othos-agent folder: the one holding agent.py, found from where this .exe
    // runs (app\ inside it), so the folder can live anywhere.
    static string FindAgentDir()
    {
        string d = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\');
        for (int i = 0; i < 3 && d != null; i++)
        {
            if (File.Exists(Path.Combine(d, "agent.py"))) return d;
            d = Path.GetDirectoryName(d);
        }
        return Path.GetDirectoryName(AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\'));
    }
    public static readonly string Py = Path.Combine(AgentDir, @".venv\Scripts\python.exe");
    public static readonly string LogDir = Path.Combine(AgentDir, "logs");
    public static readonly string StatusFile = Path.Combine(AgentDir, Status);

    [STAThread]
    static void Main()
    {
        bool first;
        using (var mutex = new Mutex(true, MutexName, out first))
        {
            if (!first) return;   // already open
            Application.EnableVisualStyles();
            Application.Run(new FirestarterForm());
        }
    }

    // run "python worker.py|smithy.py ..." and return its output (for models / set-model / log)
    public static string Run(string args) { return RunScript(Script + " " + args); }

    // a page of Othos's call-page server in a private browser window (same helper as the Othos app)
    public static void OpenPage(string url)
    {
        var psi = new ProcessStartInfo("powershell.exe",
            "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command \". '" +
            Path.Combine(AgentDir, "open-private.ps1") + "'; Open-Private '" + url + "'\"");
        psi.UseShellExecute = false;
        psi.CreateNoWindow = true;
        Process.Start(psi);
    }

    public static bool PortUp(int port)
    {
        try
        {
            using (var c = new TcpClient())
            {
                var r = c.BeginConnect("127.0.0.1", port, null, null);
                bool ok = r.AsyncWaitHandle.WaitOne(1000) && c.Connected;
                if (ok) c.EndConnect(r);
                return ok;
            }
        }
        catch { return false; }
    }

    // the downloader, with this worker's settings
    public static string Fetch(string args) { return "model_fetch.py --config " + Config + " " + args; }

    // start "python <script> ..." with its output readable line by line (downloads)
    public static Process Start(string scriptAndArgs)
    {
        var psi = new ProcessStartInfo(Py, "-u " + scriptAndArgs);
        psi.WorkingDirectory = AgentDir;
        psi.UseShellExecute = false;
        psi.CreateNoWindow = true;
        psi.RedirectStandardOutput = true;
        psi.StandardOutputEncoding = System.Text.Encoding.UTF8;
        psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
        return Process.Start(psi);
    }

    // like Run, but hands `input` to the script on stdin (an API key: never on a command line,
    // where other programs could see it)
    public static string RunWithInput(string args, string input)
    {
        var psi = new ProcessStartInfo(Py, Script + " " + args);
        psi.WorkingDirectory = AgentDir;
        psi.UseShellExecute = false;
        psi.CreateNoWindow = true;
        psi.RedirectStandardInput = true;
        psi.RedirectStandardOutput = true;
        psi.RedirectStandardError = true;
        psi.StandardOutputEncoding = System.Text.Encoding.UTF8;
        psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
        using (var p = Process.Start(psi))
        {
            p.StandardInput.WriteLine(input);
            p.StandardInput.Close();
            string o = p.StandardOutput.ReadToEnd() + p.StandardError.ReadToEnd();
            p.WaitForExit(30000);
            return o.Trim();
        }
    }

    public static string RunScript(string scriptAndArgs)
    {
        var psi = new ProcessStartInfo(Py, scriptAndArgs);
        psi.WorkingDirectory = AgentDir;
        psi.UseShellExecute = false;
        psi.CreateNoWindow = true;
        psi.RedirectStandardOutput = true;
        psi.StandardOutputEncoding = System.Text.Encoding.UTF8;
        psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
        using (var p = Process.Start(psi))
        {
            string o = p.StandardOutput.ReadToEnd();
            p.WaitForExit(30000);
            return o;
        }
    }

    // keep the previous run's log in logs\old (newest 20), like Start Othos
    public static void SaveOldLog()
    {
        try
        {
            string log = Path.Combine(LogDir, LogName + ".log");
            if (!File.Exists(log) || new FileInfo(log).Length == 0) return;
            string old = Path.Combine(LogDir, "old");
            Directory.CreateDirectory(old);
            File.Move(log, Path.Combine(old, LogName + "-" + File.GetLastWriteTime(log).ToString("yyyy-MM-dd-HHmmss") + ".log"));
            var files = new List<string>(Directory.GetFiles(old, LogName + "-*.log"));
            files.Sort((a, b) => File.GetLastWriteTime(b).CompareTo(File.GetLastWriteTime(a)));
            for (int i = 20; i < files.Count; i++) File.Delete(files[i]);
        }
        catch { }
    }
}

// No fixed-size windows (the user's rule): every window here is sizable, can't open bigger than the screen's
// free area (WindowFit.cs), and its controls follow the size. AutoAnchor sets each control's Anchor from where
// it sits, once all the controls are in (the Load event): wide ones stretch, ones by the right edge stay right,
// the biggest list or text box grows with the height, and whatever is below it stays at the bottom. A control
// that already has its own Anchor (not the default Top, Left) is left as it is. Nov 14.
// The colours of every window: Dark, Light, or Computer (follows the Windows setting for apps, and changes with it).
// Every window reads its colours from here. The Dark / Light / Computer buttons in the main window switch them all at
// once, windows that are already open included: Recolor swaps each colour of the old set for its place in the new one.
// The choice is kept in state\theme-<app>.txt. Dark is the default. Dec 15 2026, the user: "less black", and a mode for
// people who don't want the dark theme.
public enum ThemeMode { Dark, Light, Computer }

static class Theme
{
    sealed class Palette
    {
        public Color Bg, Ink, Dim, Gold, Fill, Line, Hover, Good, Red, Field, Panel, NameWrong, Accent;
        public Color[] All()
        { return new[] { Bg, Ink, Dim, Gold, Fill, Line, Hover, Good, Red, Field, Panel, NameWrong, Accent }; }
    }

    static Color C(int r, int g, int b) { return Color.FromArgb(r, g, b); }
    static Color Darker(Color c) { return Color.FromArgb((int)(c.R * 0.7), (int)(c.G * 0.7), (int)(c.B * 0.7)); }

    // two colours in one palette are never the same, so a colour always finds its own place in the other one
    static readonly Palette DarkSet = new Palette {
        Bg = C(34, 38, 37), Ink = C(220, 234, 226), Dim = C(150, 163, 156), Gold = C(231, 195, 104),
        Fill = C(47, 52, 60), Line = C(96, 88, 146), Hover = C(62, 64, 84), Good = C(120, 200, 140),
        Red = C(230, 110, 100), Field = C(41, 46, 53), Panel = C(29, 33, 32), NameWrong = C(76, 62, 22),
        Accent = FirestarterApp.Accent };
    static readonly Palette LightSet = new Palette {
        Bg = C(244, 244, 240), Ink = C(30, 38, 34), Dim = C(92, 102, 97), Gold = C(138, 96, 0),
        Fill = C(255, 255, 255), Line = C(168, 160, 206), Hover = C(232, 230, 246), Good = C(22, 110, 54),
        Red = C(176, 46, 38), Field = C(250, 250, 247), Panel = C(234, 234, 229), NameWrong = C(250, 232, 180),
        Accent = Darker(FirestarterApp.Accent) };

    static ThemeMode mode = LoadMode();
    static Palette cur = Resolve();
    static bool watching;
    static System.Threading.SynchronizationContext ui;

    public static event Action Changed;

    public static ThemeMode Mode { get { return mode; } }
    public static bool IsLight { get { return cur == LightSet; } }
    public static Color Bg { get { return cur.Bg; } }
    public static Color Ink { get { return cur.Ink; } }
    public static Color Dim { get { return cur.Dim; } }
    public static Color Gold { get { return cur.Gold; } }
    public static Color Fill { get { return cur.Fill; } }
    public static Color Line { get { return cur.Line; } }
    public static Color Hover { get { return cur.Hover; } }
    public static Color Good { get { return cur.Good; } }
    public static Color Red { get { return cur.Red; } }
    public static Color Field { get { return cur.Field; } }
    public static Color Panel { get { return cur.Panel; } }
    public static Color NameWrong { get { return cur.NameWrong; } }
    public static Color Accent { get { return cur.Accent; } }

    static string File_()
    { return Path.Combine(FirestarterApp.AgentDir, "state", "theme-" + FirestarterApp.Name.ToLowerInvariant() + ".txt"); }

    static ThemeMode LoadMode()
    {
        try
        {
            ThemeMode m;
            if (Enum.TryParse(System.IO.File.ReadAllText(File_()).Trim(), true, out m)) return m;
        }
        catch { }
        return ThemeMode.Dark;
    }

    // Windows' own setting for apps: 1 = light, 0 = dark (not there on an old Windows: dark)
    static bool WindowsIsLight()
    {
        try
        {
            object v = Microsoft.Win32.Registry.GetValue(
                @"HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize", "AppsUseLightTheme", 0);
            return v is int && (int)v == 1;
        }
        catch { return false; }
    }

    static Palette Resolve()
    { return mode == ThemeMode.Light || (mode == ThemeMode.Computer && WindowsIsLight()) ? LightSet : DarkSet; }

    public static void Set(ThemeMode m)
    {
        if (m == mode) return;
        mode = m;
        try
        {
            Directory.CreateDirectory(Path.GetDirectoryName(File_()));
            System.IO.File.WriteAllText(File_(), m.ToString());
        }
        catch { }                              // not kept for next time; still applied now
        Apply();
    }

    static void Apply()
    {
        Palette old = cur, now = Resolve();
        cur = now;
        if (old != now)
        {
            var open = new List<Form>();
            foreach (Form o in Application.OpenForms) open.Add(o);
            foreach (Form f in open) { Recolor(f, old.All(), now.All()); TitleBar(f); }
        }
        if (Changed != null) Changed();
    }

    // called for every window as it is made (AutoAnchor.Fit): a dark or light title bar, and in Computer mode a
    // change of the Windows setting is followed
    public static void Attach(Form f)
    {
        if (!watching)
        {
            watching = true;
            ui = System.Threading.SynchronizationContext.Current;
            Microsoft.Win32.SystemEvents.UserPreferenceChanged += (s, e) =>
            { if (mode == ThemeMode.Computer && ui != null) ui.Post(_ => Apply(), null); };
        }
        f.HandleCreated += (s, e) => TitleBar(f);
        TitleBar(f);
    }

    [System.Runtime.InteropServices.DllImport("dwmapi.dll")]
    static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int value, int size);

    static void TitleBar(Form f)
    {
        if (!f.IsHandleCreated) return;
        try
        {
            int dark = IsLight ? 0 : 1;
            if (DwmSetWindowAttribute(f.Handle, 20, ref dark, 4) != 0) DwmSetWindowAttribute(f.Handle, 19, ref dark, 4);
        }
        catch { }                              // an older Windows: the title bar stays as it is
    }

    static Color Swap(Color x, Color[] from, Color[] to)
    {
        int v = x.ToArgb();
        for (int i = 0; i < from.Length; i++) if (from[i].ToArgb() == v) return to[i];
        return x;
    }

    static void Recolor(Control c, Color[] from, Color[] to)
    {
        Color b = Swap(c.BackColor, from, to), f = Swap(c.ForeColor, from, to);
        if (b != c.BackColor) c.BackColor = b;
        if (f != c.ForeColor) c.ForeColor = f;
        var button = c as Button;
        if (button != null)
        {
            var a = button.FlatAppearance;
            a.BorderColor = Swap(a.BorderColor, from, to);
            a.MouseOverBackColor = Swap(a.MouseOverBackColor, from, to);
            a.MouseDownBackColor = Swap(a.MouseDownBackColor, from, to);
        }
        var link = c as LinkLabel;
        if (link != null)
        {
            link.LinkColor = Swap(link.LinkColor, from, to);
            link.ActiveLinkColor = Swap(link.ActiveLinkColor, from, to);
            link.VisitedLinkColor = Swap(link.VisitedLinkColor, from, to);
        }
        foreach (Control k in c.Controls) Recolor(k, from, to);
        c.Invalidate();
    }
}

static class AutoAnchor
{
    public static void Fit(Form f, bool dialog)
    {
        Theme.Attach(f);
        f.Load += (s, e) =>
        {
            Size open = f.ClientSize;
            Apply(f);
            if (dialog) WindowFit.ApplyDialog(f, open); else WindowFit.Apply(f, open);
        };
    }

    public static void Apply(Control parent)
    {
        int w = parent.ClientSize.Width;
        Control grower = null;
        foreach (Control c in parent.Controls)
            if ((c is ListBox || c is ListView || c is RichTextBox || (c is TextBox && ((TextBox)c).Multiline) ||
                 c is DataGridView || c is TreeView || (c is Panel && ((Panel)c).AutoScroll))
                && (grower == null || c.Height > grower.Height))
                grower = c;
        foreach (Control c in parent.Controls)
        {
            if (c.Anchor != (AnchorStyles.Top | AnchorStyles.Left)) continue;      // laid out on purpose already
            if (c.Dock != DockStyle.None) continue;
            AnchorStyles a = 0;
            bool wide = c.Width >= w * 0.5;
            bool right = !wide && c.Left > w / 2 && w - c.Right <= 40;
            a |= wide ? AnchorStyles.Left | AnchorStyles.Right : right ? AnchorStyles.Right : AnchorStyles.Left;
            if (c.Top <= 2 && c.Bottom >= parent.ClientSize.Height - 2) a |= AnchorStyles.Top | AnchorStyles.Bottom;   // a side stripe
            else if (grower != null && c == grower) a |= AnchorStyles.Top | AnchorStyles.Bottom;
            else if (grower != null && c.Top >= grower.Bottom - 2) a |= AnchorStyles.Bottom;
            else a |= AnchorStyles.Top;
            c.Anchor = a;
            if (c is Panel || c is GroupBox) Apply(c);                              // the same inside
        }
    }
}

// Pop-ups in the colours of the window they come from (the user, Nov 13: "All popups match the
// color scheme of the logo/ui it is from"): the dark background, the app's own accent (the
// Smithy's steel blue, Firestarter's ember) on a stripe and the main button, gold for a warning,
// and the purple buttons, in place of Windows' white message box. Same calls and answers as
// MessageBox.Show; closing it with X counts as No.
static class ThemedBox
{
    static Color Bg { get { return Theme.Bg; } }
    static Color Ink { get { return Theme.Ink; } }
    static Color Gold { get { return Theme.Gold; } }
    static Color PurpleFill { get { return Theme.Fill; } }
    static Color PurpleLine { get { return Theme.Line; } }
    static Color PurpleHover { get { return Theme.Hover; } }

    public static DialogResult Show(IWin32Window owner, string text, string caption)
    { return Show(owner, text, caption, MessageBoxButtons.OK, MessageBoxIcon.None, MessageBoxDefaultButton.Button1); }

    public static DialogResult Show(IWin32Window owner, string text, string caption, MessageBoxButtons buttons, MessageBoxIcon icon)
    { return Show(owner, text, caption, buttons, icon, MessageBoxDefaultButton.Button1); }

    public static DialogResult Show(IWin32Window owner, string text, string caption, MessageBoxButtons buttons,
                                    MessageBoxIcon icon, MessageBoxDefaultButton def)
    { return Show(owner, text, caption, buttons, icon, def, null); }

    // answeredElsewhere: checked every 2 seconds; when it's true (answered by voice, say), the box closes by
    // itself with Cancel, so the same question is never answered twice (Nov 14, suggestion 2)
    public static DialogResult Show(IWin32Window owner, string text, string caption, MessageBoxButtons buttons,
                                    MessageBoxIcon icon, MessageBoxDefaultButton def, Func<bool> answeredElsewhere)
    {
        bool yesNo = buttons == MessageBoxButtons.YesNo;
        Color accent = icon == MessageBoxIcon.Warning ? Gold : Theme.Accent;
        using (var f = new Form())
        {
            f.Text = caption;
            f.FormBorderStyle = FormBorderStyle.FixedDialog; f.MaximizeBox = false; f.MinimizeBox = false;
            f.ShowInTaskbar = false;
            try { f.Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }
            f.BackColor = Bg; f.ForeColor = Ink; f.Font = new Font("Segoe UI", 10f);

            var msg = new Label(); msg.Text = text; msg.ForeColor = Ink; msg.AutoSize = true;
            msg.MaximumSize = new Size(430, 0); msg.Location = new Point(30, 22);
            f.Controls.Add(msg);
            int h = Math.Max(msg.GetPreferredSize(new Size(430, 0)).Height, 22);
            int w = 490, by = 22 + h + 22;

            Func<string, DialogResult, int, bool, Button> make = (t, r, x, main) =>
            {
                var b = new Button(); b.Text = t; b.DialogResult = r; b.SetBounds(x, by, 100, 30);
                b.FlatStyle = FlatStyle.Flat; b.BackColor = PurpleFill; b.ForeColor = Ink;
                b.FlatAppearance.BorderColor = main ? accent : PurpleLine; b.FlatAppearance.MouseOverBackColor = PurpleHover;
                f.Controls.Add(b); return b;
            };
            Button first, second = null;
            if (yesNo)
            {
                first = make("Yes", DialogResult.Yes, w - 24 - 210, def != MessageBoxDefaultButton.Button2);
                second = make("No", DialogResult.No, w - 24 - 100, def == MessageBoxDefaultButton.Button2);
                f.CancelButton = second;
            }
            else { first = make("OK", DialogResult.OK, w - 24 - 100, true); f.CancelButton = first; }
            f.AcceptButton = def == MessageBoxDefaultButton.Button2 && second != null ? second : first;
            f.ClientSize = new Size(w, by + 30 + 18);

            var stripe = new Panel(); stripe.BackColor = accent; stripe.SetBounds(0, 0, 6, f.ClientSize.Height);
            f.Controls.Add(stripe);
            f.Shown += (s, e) => ((Button)f.AcceptButton).Focus();
            AutoAnchor.Fit(f, true);                    // a message box can be resized too

            // the worker windows live minimized on the taskbar: then centre on the screen, in front
            var o = owner as Form;
            bool hidden = o == null || !o.Visible || o.WindowState == FormWindowState.Minimized;
            f.StartPosition = hidden ? FormStartPosition.CenterScreen : FormStartPosition.CenterParent;
            f.TopMost = hidden;
            System.Windows.Forms.Timer watch = null;
            if (answeredElsewhere != null)
            {
                watch = new System.Windows.Forms.Timer(); watch.Interval = 2000;
                watch.Tick += (s, e) => { bool done = false; try { done = answeredElsewhere(); } catch { }
                                          if (done) { watch.Stop(); f.DialogResult = DialogResult.Cancel; } };
                f.Shown += (s, e) => watch.Start();
            }
            try { return hidden ? f.ShowDialog() : f.ShowDialog(owner); }
            finally { if (watch != null) watch.Dispose(); }
        }
    }
}

// "Which antivirus do you use?" (Nov 16, download_scan.py): shown when model_fetch says av_needed
// (Defender is off and nothing is chosen). A themed, resizable drop-down of the products, the
// installed one picked first, each with its price and what Othos can do with it; "Something else"
// and "None" come last. OK saves the pick (download_scan.py choose); Escape, X or Cancel saves
// nothing, so it's asked again next time.
static class AntivirusPicker
{
    static Color Bg { get { return Theme.Bg; } }
    static Color Ink { get { return Theme.Ink; } }
    static Color Dim { get { return Theme.Dim; } }
    static Color PurpleFill { get { return Theme.Fill; } }
    static Color PurpleLine { get { return Theme.Line; } }
    static Color PurpleHover { get { return Theme.Hover; } }

    static string S(Dictionary<string, object> d, string k)
    { return d != null && d.ContainsKey(k) && d[k] != null ? Convert.ToString(d[k]) : ""; }

    // the chosen name, or null when nothing was chosen
    public static string Ask(IWin32Window owner, System.Collections.IEnumerable products)
    {
        var list = new List<Dictionary<string, object>>();
        foreach (var o in products) { var d = o as Dictionary<string, object>; if (d != null && S(d, "name") != "") list.Add(d); }
        if (list.Count == 0) return null;
        using (var f = new Form())
        {
            f.Text = FirestarterApp.Name + ": antivirus";
            f.FormBorderStyle = FormBorderStyle.FixedDialog; f.MaximizeBox = false; f.MinimizeBox = false;
            f.ShowInTaskbar = false;
            try { f.Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }
            f.BackColor = Bg; f.ForeColor = Ink; f.Font = new Font("Segoe UI", 10f);
            f.ClientSize = new Size(500, 236);

            var msg = new Label(); msg.ForeColor = Ink; msg.SetBounds(30, 18, 450, 44);
            msg.Text = "Microsoft Defender isn't running, so downloads can't be scanned. Which antivirus do you use?";
            f.Controls.Add(msg);
            var pick = new ComboBox(); pick.DropDownStyle = ComboBoxStyle.DropDownList; pick.FlatStyle = FlatStyle.Flat;
            pick.BackColor = PurpleFill; pick.ForeColor = Ink; pick.SetBounds(30, 68, 450, 28);
            int start = -1;
            for (int i = 0; i < list.Count; i++)
            {
                var d = list[i]; bool have = Convert.ToBoolean(d.ContainsKey("installed") ? d["installed"] : false);
                pick.Items.Add(S(d, "name") + (S(d, "price") != "" ? "   (" + S(d, "price") + ")" : "") + (have ? "   installed" : ""));
                if (have && start < 0) start = i;
            }
            pick.SelectedIndex = start >= 0 ? start : 0;
            f.Controls.Add(pick);
            var note = new Label(); note.ForeColor = Dim; note.SetBounds(30, 104, 450, 66); f.Controls.Add(note);
            EventHandler show = (s, e) => { note.Text = S(list[pick.SelectedIndex], "note"); };
            pick.SelectedIndexChanged += show; show(null, null);

            Func<string, DialogResult, int, bool, Button> make = (t, r, x, main) =>
            {
                var b = new Button(); b.Text = t; b.DialogResult = r; b.SetBounds(x, 186, 100, 30);
                b.FlatStyle = FlatStyle.Flat; b.BackColor = PurpleFill; b.ForeColor = Ink;
                b.FlatAppearance.BorderColor = main ? Theme.Accent : PurpleLine;
                b.FlatAppearance.MouseOverBackColor = PurpleHover; f.Controls.Add(b); return b;
            };
            var ok = make("OK", DialogResult.OK, 500 - 24 - 210, true);
            var cancel = make("Cancel", DialogResult.Cancel, 500 - 24 - 100, false);
            f.AcceptButton = ok; f.CancelButton = cancel;
            var stripe = new Panel(); stripe.BackColor = Theme.Accent; stripe.SetBounds(0, 0, 6, f.ClientSize.Height);
            f.Controls.Add(stripe);
            f.Shown += (s, e) => pick.Focus();
            AutoAnchor.Fit(f, true);                        // sizable, like every window
            var o2 = owner as Form;
            bool hidden = o2 == null || !o2.Visible || o2.WindowState == FormWindowState.Minimized;
            f.StartPosition = hidden ? FormStartPosition.CenterScreen : FormStartPosition.CenterParent;
            f.TopMost = hidden;
            var answer = hidden ? f.ShowDialog() : f.ShowDialog(owner);
            return answer == DialogResult.OK ? S(list[pick.SelectedIndex], "name") : null;
        }
    }
}

// "Get models" window: Hugging Face (GGUF), the Ollama library, or a direct https
// link to a .gguf. The work is done by model_fetch.py, which prints progress lines.
class DownloaderForm : Form
{
    static Color Bg { get { return Theme.Bg; } }
    static Color Ink { get { return Theme.Ink; } }
    static Color Dim { get { return Theme.Dim; } }
    static Color Ember { get { return Theme.Accent; } }
    static Color Gold { get { return Theme.Gold; } }
    static Color PurpleFill { get { return Theme.Fill; } }
    static Color PurpleLine { get { return Theme.Line; } }
    static Color PurpleHover { get { return Theme.Hover; } }
    static readonly JavaScriptSerializer Json = new JavaScriptSerializer() { MaxJsonLength = 50000000 };

    readonly RadioButton srcHf = new RadioButton(), srcOllama = new RadioButton(), srcUrl = new RadioButton();
    readonly TextBox query = new TextBox();
    readonly Button search = new Button(), download = new Button(), cancel = new Button();
    readonly ListBox repos = new ListBox(), files = new ListBox();
    readonly Label hint = new Label(), info = new Label(), status = new Label();
    readonly ProgressBar bar = new ProgressBar();
    List<Dictionary<string, object>> repoList = new List<Dictionary<string, object>>(), fileList = new List<Dictionary<string, object>>();
    long free; string backend = "", folder = "";
    Process job;

    public DownloaderForm()
    {
        Text = FirestarterApp.Name + ": get models";
        // checking for new models re-checks the providers' free allowances too (worker_cloud.py free-limits;
        // only free account pages, no test requests), so the Providers window's order stays right
        ThreadPool.QueueUserWorkItem(_ => { try { FirestarterApp.Run("free-limits"); } catch { } });
        try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }
        FormBorderStyle = FormBorderStyle.FixedSingle; MaximizeBox = false; MinimizeBox = false;
        StartPosition = FormStartPosition.CenterParent;
        ClientSize = new Size(620, 560);
        AutoAnchor.Fit(this, true);                     // sizable, fits the screen (no fixed-size windows)
        BackColor = Bg; ForeColor = Ink; Font = new Font("Segoe UI", 10f);

        int x = 20;
        foreach (var r in new[] { Tuple.Create(srcHf, "Hugging Face"), Tuple.Create(srcOllama, "Ollama library"), Tuple.Create(srcUrl, "Direct link") })
        {
            r.Item1.Text = r.Item2; r.Item1.ForeColor = Ink; r.Item1.SetBounds(x, 14, 150, 26);
            r.Item1.CheckedChanged += (s, e) => { if (((RadioButton)s).Checked) SwitchSource(); };
            Controls.Add(r.Item1); x += 160;
        }
        hint.SetBounds(20, 44, 580, 22); hint.ForeColor = Dim; Controls.Add(hint);
        query.SetBounds(20, 70, 470, 28); query.BackColor = PurpleFill; query.ForeColor = Ink; query.BorderStyle = BorderStyle.FixedSingle;
        query.KeyDown += (s, e) => { if (e.KeyCode == Keys.Enter) { e.SuppressKeyPress = true; if (srcHf.Checked) DoSearch(); else UpdateInfo(); } };
        query.TextChanged += (s, e) => { if (!srcHf.Checked) UpdateInfo(); };
        Controls.Add(query);
        Style(search, "Search", 500, 69, 100); search.Click += (s, e) => DoSearch();

        repos.SetBounds(20, 108, 580, 150); files.SetBounds(20, 268, 580, 150);
        foreach (var lb in new[] { repos, files })
        {
            lb.BackColor = PurpleFill; lb.ForeColor = Ink; lb.BorderStyle = BorderStyle.FixedSingle;
            lb.IntegralHeight = false; Controls.Add(lb);
        }
        repos.SelectedIndexChanged += (s, e) => LoadFiles();
        files.SelectedIndexChanged += (s, e) => UpdateInfo();

        info.SetBounds(20, 426, 580, 44); Controls.Add(info);
        bar.SetBounds(20, 474, 580, 14); bar.Maximum = 1000; Controls.Add(bar);
        status.SetBounds(20, 492, 580, 22); status.ForeColor = Dim; Controls.Add(status);
        Style(download, "Download", 380, 516, 105); download.Click += (s, e) => StartDownload();
        Style(cancel, "Cancel", 495, 516, 105); cancel.Enabled = false;
        cancel.Click += (s, e) => StopJob("Cancelled. Starting the same download again resumes it.");

        srcHf.Checked = true;
        ThreadPool.QueueUserWorkItem(_ =>
        {
            var t = Parse(FirestarterApp.RunScript(FirestarterApp.Fetch("target")));
            try { BeginInvoke((Action)(() => {
                if (t != null) { backend = Str(t, "backend"); folder = Str(t, "folder"); free = Convert.ToInt64(t["free"]); }
                UpdateInfo(); })); } catch { }
        });
    }

    void Style(Button b, string text, int x, int y, int w)
    {
        b.Text = text; b.SetBounds(x, y, w, 32); b.FlatStyle = FlatStyle.Flat;
        b.FlatAppearance.BorderColor = PurpleLine; b.FlatAppearance.MouseOverBackColor = PurpleHover;
        b.BackColor = PurpleFill; b.ForeColor = Ink; Controls.Add(b);
    }

    static string Str(Dictionary<string, object> d, string k) { return d != null && d.ContainsKey(k) && d[k] != null ? Convert.ToString(d[k]) : ""; }
    static string Gb(double bytes) { return (bytes / 1e9).ToString(bytes < 1e10 ? "0.0" : "0") + " GB"; }
    static Dictionary<string, object> Parse(string s) { try { return Json.Deserialize<Dictionary<string, object>>(s); } catch { return null; } }

    void SwitchSource()
    {
        bool hf = srcHf.Checked;
        search.Visible = repos.Visible = files.Visible = hf;
        query.Text = "";
        hint.Text = hf ? "Search Hugging Face for GGUF models (★ = well-known publisher), then pick a file."
                  : srcOllama.Checked ? "Ollama library model name, e.g. qwen3:14b or gemma3:4b (see ollama.com/library)."
                  : "An https:// link to a .gguf file. Other file types aren't accepted.";
        UpdateInfo();
    }

    void DoSearch()
    {
        if (query.Text.Trim() == "") return;
        status.Text = "Searching…"; repos.Items.Clear(); files.Items.Clear();
        string q = query.Text.Trim().Replace("\"", "");
        ThreadPool.QueueUserWorkItem(_ =>
        {
            string o = FirestarterApp.RunScript(FirestarterApp.Fetch("search \"" + q + "\""));
            List<Dictionary<string, object>> list = null;
            try { list = Json.Deserialize<List<Dictionary<string, object>>>(o); } catch { }
            try { BeginInvoke((Action)(() => {
                repoList = list ?? new List<Dictionary<string, object>>();
                foreach (var r in repoList)
                    repos.Items.Add((Convert.ToBoolean(r["trusted"]) ? "★ " : "   ") + Str(r, "id") + "   (" +
                        Convert.ToInt64(r["downloads"]).ToString("N0") + " downloads" + (Convert.ToBoolean(r["gated"]) ? ", needs a token" : "") + ")");
                status.Text = list == null ? "Search failed: " + (Parse(o) != null ? Str(Parse(o), "message") : "no answer")
                                           : repoList.Count + " models found";
            })); } catch { }
        });
    }

    void LoadFiles()
    {
        files.Items.Clear(); fileList.Clear(); UpdateInfo();
        if (repos.SelectedIndex < 0) return;
        string repo = Str(repoList[repos.SelectedIndex], "id");
        status.Text = "Listing files…";
        ThreadPool.QueueUserWorkItem(_ =>
        {
            string o = FirestarterApp.RunScript(FirestarterApp.Fetch("files \"" + repo + "\""));
            List<Dictionary<string, object>> list = null;
            try { list = Json.Deserialize<List<Dictionary<string, object>>>(o); } catch { }
            try { BeginInvoke((Action)(() => {
                fileList = list ?? new List<Dictionary<string, object>>();
                foreach (var f in fileList)
                {
                    int parts = ((System.Collections.ArrayList)f["files"]).Count;
                    files.Items.Add(Str(f, "name") + "   " + Gb(Convert.ToDouble(f["size"])) +
                        (parts > 1 ? "   (" + parts + " parts)" : "") + (Convert.ToBoolean(f["mmproj"]) ? "   (vision add-on, not a model)" : ""));
                }
                status.Text = list == null ? "Couldn't list files: " + Str(Parse(o), "message") : fileList.Count + " .gguf files";
            })); } catch { }
        });
    }

    double SelectedSize()
    {
        return srcHf.Checked && files.SelectedIndex >= 0 ? Convert.ToDouble(fileList[files.SelectedIndex]["size"]) : 0;
    }

    void UpdateInfo()
    {
        string where = backend == "ollama" ? "Goes into Ollama (" + folder + ")" : backend == "" ? "" : "Goes into " + folder;
        double size = SelectedSize();
        info.Text = where + (free > 0 ? "\nFree space: " + Gb(free) : "") + (size > 0 ? "     Download size: " + Gb(size) : "");
        bool fits = size == 0 || size + 1e9 < free;
        info.ForeColor = fits ? Ink : Gold;
        if (!fits) info.Text += "     Not enough free space";
        bool ready = srcHf.Checked ? files.SelectedIndex >= 0 && !Convert.ToBoolean(fileList[files.SelectedIndex]["mmproj"])
                                   : query.Text.Trim() != "";
        download.Enabled = job == null && ready && fits;
    }

    void StartDownload()
    {
        string args;
        if (srcHf.Checked) args = "hf \"" + Str(repoList[repos.SelectedIndex], "id") + "\" \"" + Str(fileList[files.SelectedIndex], "name") + "\"";
        else if (srcOllama.Checked) args = "ollama \"" + query.Text.Trim().Replace("\"", "") + "\"";
        else args = "url \"" + query.Text.Trim().Replace("\"", "") + "\"";
        bar.Value = 0; status.ForeColor = Dim; status.Text = "Starting…";
        download.Enabled = false; cancel.Enabled = true;
        job = FirestarterApp.Start(FirestarterApp.Fetch(args));
        var p = job;
        ThreadPool.QueueUserWorkItem(_ =>
        {
            string line, final = null; bool ok = false;
            while ((line = p.StandardOutput.ReadLine()) != null)
            {
                var ev = Parse(line);
                if (ev == null) continue;
                string kind = Str(ev, "event");
                if (kind == "done") { ok = true; final = "Done: " + Str(ev, "model") + " is ready in the model switcher."; }
                else if (kind == "error") final = "Failed: " + Str(ev, "message");
                else if (kind == "av_needed" && ev.ContainsKey("products") && ev["products"] is System.Collections.IEnumerable)
                {
                    // Defender is off and no antivirus is chosen: ask which (download_scan.py); this
                    // download carries on, the next one uses the pick
                    var prods = (System.Collections.IEnumerable)ev["products"];
                    try { BeginInvoke((Action)(() => {
                        string name = AntivirusPicker.Ask(this, prods);
                        if (name == null) return;
                        ThreadPool.QueueUserWorkItem(__ => {
                            string r = FirestarterApp.RunScript("download_scan.py choose \"" + name.Replace("\"", "") + "\"");
                            bool saved = Parse(r) != null && Str(Parse(r), "chosen") == name;
                            try { BeginInvoke((Action)(() => {
                                if (!saved) ThemedBox.Show(this, "Couldn't save the antivirus choice. It will be asked again next time.",
                                                           FirestarterApp.Name + ": antivirus", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                            })); } catch { }
                        });
                    })); } catch { }
                }
                else if (kind == "progress")
                {
                    double done = Convert.ToDouble(ev["done"]), total = Convert.ToDouble(ev["total"]);
                    string st = Str(ev, "status");
                    try { BeginInvoke((Action)(() => {
                        bar.Value = total > 0 ? (int)Math.Min(1000, done * 1000 / total) : 0;
                        status.Text = st + (total > 0 ? "   " + Gb(done) + " of " + Gb(total) : "");
                    })); } catch { }
                }
            }
            p.WaitForExit();
            try { BeginInvoke((Action)(() => {
                if (job != p) return;   // cancelled
                job = null; cancel.Enabled = false;
                status.ForeColor = ok ? Ember : Gold;
                status.Text = final ?? "Stopped.";
                if (ok) bar.Value = bar.Maximum;
                UpdateInfo();
                // a file the virus scan or the file-type check stopped (download_scan.py): said in a box, not
                // only on the status line
                if (!ok && final != null && final.StartsWith("Failed: ") && System.Text.RegularExpressions.Regex.IsMatch(final, "quarantine|set aside|threat|isn't a real GGUF|disappeared", System.Text.RegularExpressions.RegexOptions.IgnoreCase))
                    ThemedBox.Show(this, "This download was blocked and not used.\n\n" + final.Substring("Failed: ".Length),
                                   FirestarterApp.Name + ": download blocked", MessageBoxButtons.OK, MessageBoxIcon.Warning);
            })); } catch { }
        });
    }

    void StopJob(string message)
    {
        var p = job; job = null;
        if (p != null && !p.HasExited)
        {
            try { var k = new ProcessStartInfo("taskkill", "/PID " + p.Id + " /T /F"); k.CreateNoWindow = true; k.UseShellExecute = false; Process.Start(k).WaitForExit(10000); } catch { }
        }
        cancel.Enabled = false; status.ForeColor = Gold; status.Text = message; UpdateInfo();
    }

    protected override void OnFormClosing(FormClosingEventArgs e)
    {
        if (job != null) StopJob("Cancelled.");
        base.OnFormClosing(e);
    }
}

// "Providers" window (both workers): other model providers by API key, so nobody needs to edit
// .env or the settings by hand. Local ones first. A key is typed into a hidden box, handed to
// the worker's script on stdin (worker_cloud.py: set-key) and saved encrypted by Windows
// (worker_keys.py, %LOCALAPPDATA%\Othos\keys.dat); only its last 4 characters are ever shown.
// Turning on a free tier that may train on what's sent asks Yes/No first.
class ProvidersForm : Form
{
    static Color Bg { get { return Theme.Bg; } }
    static Color Ink { get { return Theme.Ink; } }
    static Color Dim { get { return Theme.Dim; } }
    static Color Gold { get { return Theme.Gold; } }
    static Color Ok { get { return Theme.Good; } }
    static Color PurpleFill { get { return Theme.Fill; } }
    static Color PurpleLine { get { return Theme.Line; } }
    static Color PurpleHover { get { return Theme.Hover; } }
    static readonly JavaScriptSerializer Json = new JavaScriptSerializer();
    // the list of providers. Each refresh builds a new one off screen and swaps it in, so the window never goes blank
    // and keeps its scroll place; the old one is freed with its tooltips (Nov 25: it went blank and jumped to the top
    // on every change, and the old controls were never freed)
    Panel body = new BufferedPanel();
    List<ToolTip> rowTips = new List<ToolTip>();
    readonly TextBox tokensDay = new TextBox(), usdDay = new TextBox();
    readonly Label footer = new Label();
    bool filling, refreshed;
    string nextFooter = "";
    [System.Runtime.InteropServices.DllImport("user32.dll", CharSet = System.Runtime.InteropServices.CharSet.Unicode)]
    static extern IntPtr SendMessage(IntPtr h, int msg, IntPtr w, string l);
    [System.Runtime.InteropServices.DllImport("user32.dll")]
    static extern IntPtr SendMessage(IntPtr h, int msg, IntPtr w, IntPtr l);
    const int WM_SETREDRAW = 0x000B;
    class BufferedPanel : Panel { public BufferedPanel() { DoubleBuffered = true; } }
    static void Hint(TextBox b, string text) { b.HandleCreated += (s, e) => SendMessage(b.Handle, 0x1501, (IntPtr)1, text); }  // EM_SETCUEBANNER

    public ProvidersForm() : this(true) { }

    // load = false only for tests\providers_refresh_harness.cs: it fills the list itself and nothing asks the worker
    internal ProvidersForm(bool load)
    {
        Text = FirestarterApp.Name + ": providers";
        try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }
        FormBorderStyle = FormBorderStyle.FixedSingle; MaximizeBox = false; MinimizeBox = false;
        StartPosition = FormStartPosition.CenterParent;
        ClientSize = new Size(760, 640);
        AutoAnchor.Fit(this, true);
        BackColor = Bg; ForeColor = Ink; Font = new Font("Segoe UI", 9.5f);

        var head = new Label();
        head.Text = "Local first: these run on this PC and nothing leaves it. Cloud providers get only what a task " +
                    "would give the local model, after the redaction filter, and only while switched On. " +
                    "Switch order 1, 2, 3...: used one after another as free tokens run out, then this PC.";
        head.ForeColor = Dim; head.SetBounds(16, 8, 728, 56);
        Controls.Add(head);
        body.SetBounds(10, 66, 740, 484); body.AutoScroll = true; body.BackColor = Bg;
        Controls.Add(body);

        AddLabel(this, "Limit per day:", 16, 564, 140, Dim);
        tokensDay.SetBounds(160, 561, 100, 24); StyleBox(tokensDay); Controls.Add(tokensDay);
        Hint(tokensDay, "no limit");                     // empty = no daily token limit for this worker (Nov 27)
        AddLabel(this, "tokens each,", 264, 564, 90, Dim);
        usdDay.SetBounds(356, 561, 60, 24); StyleBox(usdDay); Controls.Add(usdDay);
        AddLabel(this, "dollars in all (dollars count once prices are set)", 420, 564, 330, Dim);
        var saveLimits = MakeButton(this, "Save limits", 16, 596, 120);
        saveLimits.Click += (s, e) => SaveLimits();
        var close = MakeButton(this, "Close", 624, 596, 120);
        close.Click += (s, e) => Close();
        // Refresh: reads .env and the saved keys again, so a key added to .env shows here (and in the
        // Smithy's Provider list) without closing anything; each task reads the keys fresh anyway
        var refresh = MakeButton(this, "Refresh", 498, 596, 120);
        refresh.Click += (s, e) =>
        {
            footer.Text = "Checking free allowances…";
            ThreadPool.QueueUserWorkItem(_ => { FirestarterApp.Run("free-limits");
                try { BeginInvoke((Action)(() => { refreshed = true; Reload(); })); } catch { } });
        };
        // the switch order from the ranking: providers that are On, ready and give something free
        var sort = MakeButton(this, "Sort by free allowance", 142, 596, 180);
        sort.Click += (s, e) => ThreadPool.QueueUserWorkItem(_ => { FirestarterApp.Run("switch-sort");
            try { BeginInvoke((Action)(() => { nextFooter = "Switch order sorted, most free first."; Reload(); })); } catch { } });
        footer.SetBounds(328, 602, 166, 40); footer.ForeColor = Dim; Controls.Add(footer);
        if (load) Reload();
    }

    static void StyleBox(TextBox t) { t.BackColor = PurpleFill; t.ForeColor = Ink; t.BorderStyle = BorderStyle.FixedSingle; }

    static Label AddLabel(Control parent, string text, int x, int y, int w, Color c, bool bold = false)
    {
        var l = new Label(); l.Text = text; l.ForeColor = c; l.SetBounds(x, y, w, 20);
        if (bold) l.Font = new Font("Segoe UI Semibold", 10f);
        parent.Controls.Add(l); return l;
    }

    static Button MakeButton(Control parent, string text, int x, int y, int w)
    {
        var b = new Button(); b.Text = text; b.SetBounds(x, y, w, 26); b.FlatStyle = FlatStyle.Flat;
        b.FlatAppearance.BorderColor = PurpleLine; b.FlatAppearance.MouseOverBackColor = PurpleHover;
        b.BackColor = PurpleFill; b.ForeColor = Ink; parent.Controls.Add(b); return b;
    }

    static string S(Dictionary<string, object> d, string k) { return d != null && d.ContainsKey(k) && d[k] != null ? Convert.ToString(d[k]) : ""; }
    static bool B(Dictionary<string, object> d, string k) { return d != null && d.ContainsKey(k) && d[k] is bool && (bool)d[k]; }

    void Reload()
    {
        footer.Text = "Reading…";
        ThreadPool.QueueUserWorkItem(_ =>
        {
            Dictionary<string, object> m = null;
            try { m = Json.Deserialize<Dictionary<string, object>>(FirestarterApp.Run("providers")); } catch { }
            try { BeginInvoke((Action)(() => Fill(m))); } catch { }
        });
    }

    void Fill(Dictionary<string, object> m)
    {
        // nothing read: the list stays as it was (not emptied), and the footer says so
        if (m == null) { footer.Text = "Couldn't read the providers."; return; }
        filling = true;
        Panel old = body;
        List<ToolTip> oldTips = rowTips;
        int scrollY = -old.AutoScrollPosition.Y;
        // the new list, built off screen (not on the window yet) at the old one's place and size
        body = new BufferedPanel();
        body.Bounds = old.Bounds; body.Anchor = old.Anchor; body.AutoScroll = true; body.BackColor = Bg;
        rowTips = new List<ToolTip>();
        body.SuspendLayout();
        tokensDay.Text = S(m, "max_tokens_per_day"); usdDay.Text = S(m, "max_usd_per_day");
        int y = 6;
        string section = "";
        foreach (Dictionary<string, object> p in (System.Collections.ArrayList)m["providers"])
        {
            string where = S(p, "where");
            string sec = where == "local" ? "On this PC" : B(p, "paid_only") ? "Cloud: paid only"
                       : "Cloud: free allowance, most to least";
            if (sec != section) { section = sec; AddLabel(body, sec.ToUpper(), 6, y, 400, Gold, true); y += 26; }
            y += AddRow(p, y);
        }
        body.ResumeLayout();
        // swap in one step: the window doesn't draw until the new list is in place and scrolled to where the old one was
        bool hold = IsHandleCreated;
        if (hold) SendMessage(Handle, WM_SETREDRAW, IntPtr.Zero, IntPtr.Zero);
        try
        {
            Controls.Add(body);
            Controls.Remove(old);
            body.AutoScrollPosition = new Point(0, scrollY);       // past the end it stops at the end
        }
        finally
        {
            if (hold) { SendMessage(Handle, WM_SETREDRAW, (IntPtr)1, IntPtr.Zero); Refresh(); }
        }
        old.Dispose();                                             // frees every control on it
        foreach (var t in oldTips) t.Dispose();
        footer.Text = nextFooter != "" ? nextFooter : refreshed ? "Read .env and saved keys again at " + DateTime.Now.ToString("h:mm tt") + "." : "";
        nextFooter = "";
        refreshed = false;
        filling = false;
    }

    // returns the row's height
    int AddRow(Dictionary<string, object> p, int y)
    {
        string name = S(p, "name"), label = S(p, "label"), where = S(p, "where");
        bool needsKey = B(p, "needs_key"), trains = B(p, "trains"), cloud = where == "cloud";
        var title = AddLabel(body, label + (where == "proxy" ? "  (on this PC, then cloud)" : ""), 6, y, 300, Ink, true);
        title.AutoSize = true;
        string exp = S(p, "key_expires");
        if (exp != "")                                  // keys that report an end date (Cloudflare, OpenRouter, Hugging Face)
            AddLabel(body, "key ends " + exp, title.Right + 8, y + 1, 180, B(p, "key_expires_soon") ? Gold : Dim);
        int line = y + 20;
        if (cloud)
        {
            // what it gives away (live figure when known), a link to its own limits page
            string live = S(p, "free_live"), free = S(p, "free"), src = S(p, "free_source");
            string bills = S(p, "bills"), paid = S(p, "paid_text");   // it bills: price and today's spend (Nov 23)
            bool unpriced = bills != "" && paid.StartsWith("no price");
            string text = bills != "" ? "Paid: " + paid + (live != "" && !unpriced ? "; " + live : "")
                        : B(p, "paid_only") ? "Paid only" + (live != "" ? ": " + live : "")
                        : "Free: " + (live != "" ? live : free + (S(p, "free_checked") != "" ? " (checked " + Checked(S(p, "free_checked")) + ")" : ""))
                          + (B(p, "free_stale") ? ", worth re-checking" : "");
            // wraps onto as many lines as it needs (Nov 25: a long "Paid: ..." line was cut off with "...", and
            // the switch-order box on its right means it can't simply grow wider)
            // the window's own font: the list is built off the window, where it would still have the default font
            // (Nov 25: measured in that, the second line came out 28 pixels tall and was cut; it needs 36)
            int flH = WrappedHeight(text, Font, 540);
            var fl = new LinkLabel(); fl.Text = text; fl.SetBounds(6, line, 540, flH);
            fl.LinkColor = fl.ActiveLinkColor = fl.VisitedLinkColor = unpriced || B(p, "free_stale") ? Gold
                         : bills != "" ? Ink : B(p, "paid_only") ? Dim : Ok;
            if (bills != "") RowTip().SetToolTip(fl, "Paid because " + bills + ".");
            fl.LinkBehavior = LinkBehavior.HoverUnderline;
            if (src != "") fl.Click += (s, e) => { try { Process.Start(src); } catch { } };
            body.Controls.Add(fl);
            line += flH;
        }
        string note = S(p, "note") + (trains ? " Its free tier may use what's sent for training." : "");
        bool addSecond = B(p, "can_add_second");      // a second account's key (Nov 16: a personal and a business one)
        var n = AddLabel(body, note, 6, line, addSecond ? 550 : 690, trains ? Gold : Dim);
        if (addSecond)
        {
            var more = new LinkLabel(); more.Text = "Add a 2nd key"; more.LinkColor = more.ActiveLinkColor = more.VisitedLinkColor = Gold;
            more.LinkBehavior = LinkBehavior.HoverUnderline; more.SetBounds(560, line, 136, 20);
            more.TextAlign = ContentAlignment.TopRight; body.Controls.Add(more);
            RowTip().SetToolTip(more, "A key from another " + label + " account: its own row, On switch, switch order and daily limit.");
            more.Click += (s, e) => ThreadPool.QueueUserWorkItem(_ => { string r = FirestarterApp.Run("add-second " + name).Trim();
                try { BeginInvoke((Action)(() => { if (r != "saved") ThemedBox.Show(this, r, Text); Reload(); })); } catch { } });
        }
        int y2 = line + 24;

        var on = new CheckBox(); on.Text = "On"; on.ForeColor = Ink; on.SetBounds(6, y2 + 2, 50, 22);
        on.Checked = B(p, "on");
        body.Controls.Add(on);

        TextBox key = null;
        if (needsKey)
        {
            key = new TextBox(); key.SetBounds(60, y2, 170, 24); StyleBox(key); key.UseSystemPasswordChar = true;
            body.Controls.Add(key);
            string shown = S(p, "key");
            bool bad = B(p, "key_bad");                 // the provider itself refused it (free-limits)
            var keyState = AddLabel(body, shown == "" ? "no key" : shown + (bad ? "  refused" : S(p, "key_from") == ".env" ? " (.env)" : ""),
                                    234, y2 + 3, 150, shown == "" ? Dim : bad ? Gold : Ok);
            var save = MakeButton(body, "Save key", 388, y2 - 1, 72);
            var k = key;
            save.Click += (s, e) =>
            {
                string v = k.Text.Trim(); k.Text = "";
                if (v == "") return;
                ThreadPool.QueueUserWorkItem(_ => { string r = FirestarterApp.RunWithInput("set-key " + name, v);
                    try { BeginInvoke((Action)(() => { if (r != "saved") ThemedBox.Show(this, r, Text); Reload(); })); } catch { } });
            };
            // a second key's row with no key yet can be taken away too
            if (S(p, "key_from") == "saved" || (S(p, "second_of") != "" && shown == ""))
            {
                var del = MakeButton(body, "Remove", 464, y2 - 1, 62);
                del.Click += (s, e) => ThreadPool.QueueUserWorkItem(_ => { FirestarterApp.Run("del-key " + name);
                    try { BeginInvoke((Action)Reload); } catch { } });
            }
        }
        else AddLabel(body, "no key needed", 60, y2 + 3, 190, Dim);

        var model = new TextBox(); model.SetBounds(530, y2, 112, 24); StyleBox(model); model.Text = S(p, "model");
        Hint(model, "model name");
        body.Controls.Add(model);
        var tip = RowTip(); tip.SetToolTip(model, "The model " + label + " runs, as its own site names it. Saved when you press Enter or leave the box.");
        var result = AddLabel(body, "", 330, y, 266, Dim);
        result.TextAlign = ContentAlignment.TopRight; result.AutoEllipsis = true;
        // a long reason (a failed test, a "not ready") doesn't fit on the row: hover shows it, a click shows it
        // whole in a box that can be copied from (Nov 15: the reason for a failed test was cut off)
        string fullResult = "";
        // a test's answer can come back after a refresh freed this row (Nov 25): then there is nothing to show it on
        Action<string, Color> showResult = (r, c) => { if (result.IsDisposed) return; fullResult = r; result.Text = r; result.ForeColor = c;
            tip.SetToolTip(result, r); result.Cursor = r.Length > 40 ? Cursors.Hand : Cursors.Default; };
        result.Click += (s, e) => { if (fullResult.Length > 40) ThemedBox.Show(this, fullResult, label + " test"); };
        string problem = S(p, "problem");
        if (problem != "") showResult("Not ready: " + problem, Gold);
        else if (B(p, "out")) showResult("Out of free tokens for now (switching skips it)", Dim);
        if (cloud) AddSwitchBox(p, name, label, y + 20, tip);
        string savedModel = model.Text;
        Action<bool> saveModel = reload => { string v = model.Text.Trim().Replace("\"", "");
            if (v == savedModel) return;
            savedModel = v;
            ThreadPool.QueueUserWorkItem(_ => { FirestarterApp.Run("provider-set " + name + " \"model=" + v + "\"");
                if (reload) try { BeginInvoke((Action)Reload); } catch { } }); };
        model.Leave += (s, e) => saveModel(false);   // no redraw here: it would clear a key being typed
        model.KeyDown += (s, e) => { if (e.KeyCode == Keys.Enter) { e.SuppressKeyPress = true; saveModel(true); } };
        var test = MakeButton(body, "Test", 646, y2 - 1, 50);
        test.Click += (s, e) =>
        {
            if (ThemedBox.Show(this, "Send " + label + " one tiny request (“Reply with the single word OK”)? " +
                    "Nothing of yours is sent. A cloud provider may charge a fraction of a cent.", Text,
                    MessageBoxButtons.YesNo, MessageBoxIcon.Question) != DialogResult.Yes) return;
            showResult("Testing…", Dim);
            ThreadPool.QueueUserWorkItem(_ => { string r = FirestarterApp.Run("test-provider " + name).Trim();
                try { BeginInvoke((Action)(() => showResult(r, r.StartsWith("Works") ? Ok : Gold))); } catch { } });
        };
        var keyBox = key;
        string page = S(p, "key_page");
        if (page != "")
        {
            var link = new LinkLabel(); link.Text = needsKey ? "Get a key" : "Website"; link.LinkColor = Gold;
            link.SetBounds(600, y + 2, 96, 20); link.TextAlign = ContentAlignment.TopRight; body.Controls.Add(link);
            link.Click += (s, e) => { try { Process.Start(page); } catch { } };
        }
        on.CheckedChanged += (s, e) =>
        {
            if (filling) return;
            if (on.Checked && needsKey && S(p, "key") == "" && (keyBox == null || keyBox.Text.Trim() == ""))
            {
                ThemedBox.Show(this, "Save a key for " + label + " first.", Text);
                filling = true; on.Checked = false; filling = false; return;
            }
            string extra = "";
            if (on.Checked && trains && !B(p, "accepted"))
            {
                var a = ThemedBox.Show(this, label + "'s free tier may use what's sent to improve its products " +
                    "(training). Allow it for " + label + "?", Text, MessageBoxButtons.YesNo, MessageBoxIcon.Warning);
                if (a != DialogResult.Yes) { filling = true; on.Checked = false; filling = false; return; }
                extra = " accept=yes";
            }
            if (!on.Checked && trains) extra = " accept=no";
            string arg = "provider-set " + name + (on.Checked ? " on" : " off") + extra;
            ThreadPool.QueueUserWorkItem(_ => { FirestarterApp.Run(arg); try { BeginInvoke((Action)Reload); } catch { } });
        };
        return y2 + 40 - y;
    }

    // a tooltip for a row: kept with the list it belongs to, and freed with it on the next refresh
    ToolTip RowTip() { var t = new ToolTip(); rowTips.Add(t); return t; }

    // how tall a line of text is when it wraps at this width (one line: 20); tests\providers_wrap_harness.cs checks it
    internal static int WrappedHeight(string text, Font font, int width)
    {
        return Math.Max(20, TextRenderer.MeasureText(text, font, new Size(width, int.MaxValue), TextFormatFlags.WordBreak).Height + 2);
    }

    // "Switch order": 1st, 2nd... for the providers to use one after another as free tokens run out
    // (worker_cloud.py Chain; cloud.switch_order). "-" = not in it.
    void AddSwitchBox(Dictionary<string, object> p, string name, string label, int y, ToolTip tip)
    {
        AddLabel(body, "Switch order", 554, y + 1, 84, Dim);
        var box = new ComboBox(); box.SetBounds(640, y - 2, 56, 24);
        box.DropDownStyle = ComboBoxStyle.DropDownList; box.FlatStyle = FlatStyle.Flat;
        box.BackColor = PurpleFill; box.ForeColor = Ink; box.DrawMode = DrawMode.OwnerDrawFixed; box.ItemHeight = 18;
        box.DrawItem += (s, e) =>
        {
            bool sel = (e.State & DrawItemState.Selected) != 0 && (e.State & DrawItemState.ComboBoxEdit) == 0;
            using (var bg = new SolidBrush(sel ? PurpleLine : PurpleFill)) e.Graphics.FillRectangle(bg, e.Bounds);
            if (e.Index >= 0)
                TextRenderer.DrawText(e.Graphics, box.Items[e.Index].ToString(), box.Font,
                    new Rectangle(e.Bounds.X + 4, e.Bounds.Y, e.Bounds.Width - 4, e.Bounds.Height), Ink,
                    TextFormatFlags.VerticalCenter | TextFormatFlags.Left);
        };
        box.Items.Add("-");
        for (int i = 1; i <= 9; i++) box.Items.Add(i.ToString());
        int order = 0; int.TryParse(S(p, "order"), out order);
        box.SelectedIndex = order >= 0 && order <= 9 ? order : 0;
        tip.SetToolTip(box, "Use providers one after another: when " + label + " runs out of free tokens, the job " +
                            "carries on with the next number, and last on this PC's model. \"-\" leaves it out.");
        body.Controls.Add(box);
        box.SelectedIndexChanged += (s, e) =>
        {
            if (filling) return;
            string arg = "provider-set " + name + " order=" + box.SelectedIndex;
            ThreadPool.QueueUserWorkItem(_ => { FirestarterApp.Run(arg); try { BeginInvoke((Action)Reload); } catch { } });
        };
    }

    static string Checked(string ymd)
    {
        DateTime d;
        return DateTime.TryParseExact(ymd, "yyyy-MM-dd", System.Globalization.CultureInfo.InvariantCulture,
                                      System.Globalization.DateTimeStyles.None, out d) ? d.ToString("MMM d") : ymd;
    }

    void SaveLimits()
    {
        double t = 0, u;
        // an empty tokens box = no daily token limit for this worker (Nov 27: the limit is The Smithy's, for its
        // repeated test runs); the dollar limit always needs a number
        bool noTokenLimit = tokensDay.Text.Trim() == "";
        if ((!noTokenLimit && (!double.TryParse(tokensDay.Text.Trim(), out t) || t < 0)) ||
            !double.TryParse(usdDay.Text.Trim(), out u) || u < 0)
        { footer.Text = "Limits must be numbers, 0 or more (tokens may be left empty: no limit)."; return; }
        string arg = "set-limits " + (noTokenLimit ? "none" : ((long)t).ToString()) + " " +
                     u.ToString(System.Globalization.CultureInfo.InvariantCulture);
        ThreadPool.QueueUserWorkItem(_ => { string r = FirestarterApp.Run(arg).Trim();
            try { BeginInvoke((Action)(() => footer.Text = r == "saved" ? "Limits saved." : r)); } catch { } });
    }
}

#if !SMITHY
// The front of the Firestarter window (the user, Dec 16 2026: a full window of its own, "I like it"): jobs on the left, the
// conversation in the middle, a box to type in at the bottom. What the box can do, and the plan shown before anything is
// queued, is chat.py; Keep it and Discard go through the queue's review gate there. Everything that was on the front
// before is one press away (Settings). Under Settings: whether Othos is there (only when Firestarter was added to Othos),
// then Terms, Privacy and Updates.
class ChatView : Panel
{
    readonly FirestarterForm owner;
    readonly FlowLayoutPanel list = new FlowLayoutPanel(), talk = new FlowLayoutPanel();
    readonly TextBox box = new TextBox();
    readonly Button send = new Button(), othos = new Button();
    public readonly bool WithOthos = File.Exists(Path.Combine(FirestarterApp.AgentDir, "agent.py"));
    string lastJobs = "", lastSign = "";
    Dictionary<string, object> data;                        // the last job and site list read
    string open = "new", openSub = "";                      // which row is turned down: one at a time, and one inside it
    string want = "", siteKind = "", siteName = "";         // what the row picked on the left says the typing is for
    readonly Label askLabel = new Label();
    const string AskPlain = "What should Firestarter do?";

    static Button Make(string text, bool accent)
    {
        var b = new Button(); b.Text = text; b.Height = 34; b.FlatStyle = FlatStyle.Flat; b.Font = new Font("Segoe UI", 9.5f);
        b.BackColor = Theme.Fill; b.ForeColor = Theme.Ink; b.FlatAppearance.BorderColor = accent ? Theme.Accent : Theme.Line;
        b.FlatAppearance.MouseOverBackColor = Theme.Hover; b.UseVisualStyleBackColor = false; b.UseMnemonic = false;
        SiteBuildForm.ReadableWhenOff(b);
        return b;
    }

    public ChatView(FirestarterForm form)
    {
        owner = form; BackColor = Theme.Bg;

        var rail = new Panel(); rail.Name = "rail"; rail.Dock = DockStyle.Left; rail.Width = 230; rail.BackColor = Theme.Bg;
        rail.Padding = new Padding(10, 6, 8, 6);
        list.Dock = DockStyle.Fill; list.FlowDirection = FlowDirection.TopDown; list.WrapContents = false; list.AutoScroll = true;
        list.BackColor = Theme.Bg;
        var foot = new Panel(); foot.Dock = DockStyle.Bottom; foot.BackColor = Theme.Bg;
        var links = new FlowLayoutPanel(); links.Dock = DockStyle.Bottom; links.Height = 24; links.BackColor = Theme.Bg;
        links.WrapContents = false;
        links.Controls.Add(Link("Terms", () => NotWritten("Terms and conditions")));
        links.Controls.Add(Link("Privacy", () => NotWritten("Privacy policy")));
        links.Controls.Add(Link("Updates", () => owner.CheckForUpdates()));
        var settings = Row("Settings", 0, () => owner.ShowSettings(true)); settings.Name = "settings"; settings.Dock = DockStyle.Bottom;
        othos.Name = "othos"; othos.Dock = DockStyle.Bottom; Flat(othos, 0); othos.ForeColor = Theme.Dim;
        othos.Click += (s, e) => AboutOthos();
        // added bottom-up: the last one added docks first, at the very bottom
        foot.Controls.Add(settings);
        if (WithOthos) foot.Controls.Add(othos);
        foot.Controls.Add(links);
        foot.Height = 26 + (WithOthos ? 26 : 0) + 24;
        rail.Controls.Add(list); rail.Controls.Add(foot);
        FillRail();

        var main = new Panel(); main.Dock = DockStyle.Fill; main.BackColor = Theme.Bg; main.Padding = new Padding(8, 0, 10, 8);
        // the toolbars for each kind of site and builder will go here (later)
        var tools = new Label(); tools.Name = "toolbar"; tools.Dock = DockStyle.Top; tools.Height = 26; tools.ForeColor = Theme.Dim;
        tools.BackColor = Theme.Panel; tools.TextAlign = ContentAlignment.MiddleLeft; tools.Font = new Font("Segoe UI", 8.5f);
        tools.Text = "  Tools for your kind of site will appear here.";
        talk.Name = "talk"; talk.Dock = DockStyle.Fill; talk.FlowDirection = FlowDirection.TopDown; talk.WrapContents = false;
        talk.AutoScroll = true; talk.BackColor = Theme.Bg; talk.Padding = new Padding(4, 8, 4, 8);
        talk.SizeChanged += (s, e) => { foreach (Control c in talk.Controls) if (c is Label) c.MaximumSize = new Size(Wide(), 0); };
        var entry = new Panel(); entry.Dock = DockStyle.Bottom; entry.Height = 34; entry.BackColor = Theme.Bg;
        box.Name = "ask"; box.Dock = DockStyle.Fill; box.Font = new Font("Segoe UI", 12.5f); box.BackColor = Theme.Field;
        box.ForeColor = Theme.Ink; box.BorderStyle = BorderStyle.FixedSingle; box.MaxLength = 4000;
        box.KeyDown += (s, e) => { if (e.KeyCode == Keys.Enter) { e.SuppressKeyPress = true; Send(); } };
        var mic = Make("Mic", false); mic.Name = "mic"; mic.Dock = DockStyle.Right; mic.Width = 56; mic.Enabled = false;
        send.Name = "send"; send.Text = "Send"; send.Dock = DockStyle.Right; send.Width = 90; send.FlatStyle = FlatStyle.Flat;
        send.Font = new Font("Segoe UI Semibold", 10f); send.BackColor = Theme.Fill; send.ForeColor = Theme.Ink;
        send.FlatAppearance.BorderColor = Theme.Accent; send.FlatAppearance.BorderSize = 2;
        send.FlatAppearance.MouseOverBackColor = Theme.Hover; send.UseVisualStyleBackColor = false;
        send.Click += (s, e) => Send();
        entry.Controls.Add(box); entry.Controls.Add(mic); entry.Controls.Add(send);
        var ask = askLabel; ask.Text = AskPlain; ask.Name = "askLabel"; ask.UseMnemonic = false; ask.Dock = DockStyle.Bottom; ask.Height = 22;
        ask.ForeColor = Theme.Dim; ask.BackColor = Theme.Bg; ask.Font = new Font("Segoe UI", 9f);
        ask.TextAlign = ContentAlignment.BottomLeft;
        main.Controls.Add(talk); main.Controls.Add(ask); main.Controls.Add(entry); main.Controls.Add(tools);

        Controls.Add(main); Controls.Add(rail);
        ShowOthos();
        Say("Type what you want done, for example \"write a post about winter yarn\" or \"build me a site\". " +
            "You'll see the plan first, and nothing is made until you say yes.", false);
    }

    LinkLabel Link(string text, Action pressed)
    {
        var l = new LinkLabel(); l.Text = text; l.AutoSize = true; l.Font = new Font("Segoe UI", 8.5f);
        l.LinkColor = l.ActiveLinkColor = l.VisitedLinkColor = Theme.Dim; l.BackColor = Theme.Bg;
        l.Margin = new Padding(0, 4, 10, 0); l.LinkClicked += (s, e) => pressed();
        return l;
    }

    void NotWritten(string what)
    { ThemedBox.Show(owner, what + ": this isn't written yet.", "Firestarter: " + what.ToLowerInvariant()); }

    // ---- Othos ----
    static bool OthosRunning()
    {
        try
        {
            foreach (var p in System.Net.NetworkInformation.IPGlobalProperties.GetIPGlobalProperties().GetActiveTcpListeners())
                if (p.Port == 8081) return true;        // the Othos agent's own port (start-othos.ps1)
        }
        catch { }
        return false;
    }

    void ShowOthos() { if (WithOthos) othos.Text = OthosRunning() ? "●  Othos is running" : "○  Othos is not running"; }

    void AboutOthos()
    {
        ShowOthos();
        ThemedBox.Show(owner, (OthosRunning() ? "Othos is running. You can ask it for Firestarter jobs by voice or typing, and they join the list here."
                                              : "Othos isn't running. Firestarter works without it; start Othos to ask for jobs by voice.") +
                       "\n\nThere are no other Othos settings here yet.", "Firestarter: Othos");
    }

    // ---- the conversation ----
    int Wide() { return Math.Max(160, talk.ClientSize.Width - 36); }

    public void Say(string text, bool mine)
    {
        var l = new Label(); l.AutoSize = true; l.MaximumSize = new Size(Wide(), 0); l.UseMnemonic = false;
        l.Text = text; l.Padding = new Padding(10, 7, 10, 7); l.Margin = new Padding(mine ? 40 : 0, 0, 0, 8);
        l.BackColor = mine ? Theme.Fill : Theme.Panel; l.ForeColor = Theme.Ink; l.Font = new Font("Segoe UI", 10.5f);
        talk.Controls.Add(l); talk.ScrollControlIntoView(l);
    }

    // a row of buttons under what was said; one press and the row is used up
    void Choices(params KeyValuePair<string, Action>[] choices)
    {
        var row = new FlowLayoutPanel(); row.AutoSize = true; row.BackColor = Theme.Bg; row.Margin = new Padding(0, 0, 0, 8);
        foreach (var c in choices)
        {
            var b = Make(c.Key, row.Controls.Count == 0); b.AutoSize = true; b.Padding = new Padding(8, 0, 8, 0);
            var act = c.Value;
            b.Click += (s, e) => { foreach (Control x in row.Controls) x.Enabled = false; act(); };
            row.Controls.Add(b);
        }
        talk.Controls.Add(row); talk.ScrollControlIntoView(row);
    }

    static KeyValuePair<string, Action> On(string text, Action a) { return new KeyValuePair<string, Action>(text, a); }

    public void Clear()
    {
        while (talk.Controls.Count > 0) talk.Controls[0].Dispose();
        Pick("", "", "");
        Say("What would you like done?", false);
    }

    // JSON with everything past ASCII written as \uXXXX: the pipe to Python would otherwise garble it
    static string Json(object o)
    {
        var sb = new System.Text.StringBuilder();
        foreach (char ch in new JavaScriptSerializer().Serialize(o))
            if (ch < 128) sb.Append(ch); else sb.AppendFormat("\\u{0:x4}", (int)ch);
        return sb.ToString();
    }

    static Dictionary<string, object> Call(string args, string input)
    {
        try
        {
            foreach (var line in FirestarterApp.RunWithInput(args, input).Split('\n'))
                if (line.StartsWith("{")) return new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(line);
        }
        catch { }
        return new Dictionary<string, object> { { "error", "That didn't work just now. The work log may say why." } };
    }

    void Ask(string args, string input, Action<Dictionary<string, object>> then)
    {
        ThreadPool.QueueUserWorkItem(_ =>
        {
            var r = Call(args, input);
            try { BeginInvoke((Action)(() => then(r))); } catch { }       // the window may be closing
        });
    }

    static string Str(Dictionary<string, object> d, string k)
    { return d != null && d.ContainsKey(k) && d[k] != null ? Convert.ToString(d[k]) : ""; }

    void Send()
    {
        string text = box.Text.Trim();
        if (text == "" || !send.Enabled) return;
        Say(text, true); box.Clear(); send.Enabled = false;
        if (want == "address") { SaveSite(text); return; }
        var sent = new Dictionary<string, object> { { "text", text }, { "want", want }, { "site", siteKind }, { "site_name", siteName } };
        Ask("chat-propose", Json(sent), r =>
        {
            send.Enabled = true;
            if (Str(r, "error") != "") { Say(Str(r, "error"), false); return; }
            Say(Str(r, "say"), false);
            var action = r.ContainsKey("action") ? r["action"] as Dictionary<string, object> : null;
            if (action == null) return;                  // the row stays picked: say it again with more words
            Pick("", "", "");
            if (Str(action, "open") == "build")
                Choices(On("Open New site build", () => Build(null)));
            else
                Choices(On("Yes, do it", () => Start(action)), On("No", () => Say("Nothing was made.", false)));
        });
    }

    void Start(Dictionary<string, object> action)
    {
        Ask("chat-go --approved", Json(action), r =>
        {
            Say(Str(r, "error") != "" ? Str(r, "error")
                : "Added to your jobs as task " + Str(r, "task") + ". When it's ready it shows under Waiting for your review.", false);
            RefreshJobs();
        });
    }

    void Open(string id)
    {
        Ask("chat-result " + int.Parse(id), "", r =>
        {
            if (Str(r, "error") != "") { Say(Str(r, "error"), false); return; }
            Say("Task " + Str(r, "id") + ": " + Str(r, "title") + "\n\n" + Str(r, "text"), false);
            if (Str(r, "status") == "review")
                Choices(On("Keep it", () => Decide(id, "kept")), On("Discard", () => Decide(id, "discarded")));
        });
    }

    void Decide(string id, string verdict)
    {
        Ask("chat-decide " + int.Parse(id) + " " + verdict, "", r =>
        {
            Say(Str(r, "error") != "" ? Str(r, "error") : verdict == "kept" ? "Kept." : "Discarded.", false);
            RefreshJobs();
        });
    }

    // ---- the job list ----
    // called with each status reading; the list is asked for again only when the worker's numbers move
    public void Status(string sign)
    {
        ShowOthos();
        if (sign == lastSign) return;
        lastSign = sign;
        RefreshJobs();
    }

    public void RefreshJobs()
    {
        Ask("chat-jobs", "", r =>
        {
            if (Str(r, "error") != "") return;
            string now = new JavaScriptSerializer().Serialize(r);
            if (now == lastJobs) return;
            lastJobs = now; data = r;
            FillRail();
        });
    }

    // ---- the turn-down rows ----
    static void Flat(Button b, int level)
    {
        b.Height = 26; b.Width = 192; b.FlatStyle = FlatStyle.Flat; b.FlatAppearance.BorderSize = 0;
        b.BackColor = Theme.Bg; b.ForeColor = Theme.Ink; b.FlatAppearance.MouseOverBackColor = Theme.Hover;
        b.UseVisualStyleBackColor = false; b.UseMnemonic = false; b.AutoEllipsis = true; b.TextAlign = ContentAlignment.MiddleLeft;
        b.Font = new Font("Segoe UI", level == 0 ? 10f : 9.5f); b.Margin = new Padding(0);
        b.Padding = new Padding(level * 14, 0, 0, 0);
    }

    static Button Row(string text, int level, Action pressed)
    {
        var b = new Button(); Flat(b, level); b.Text = text;
        b.Click += (s, e) => pressed();
        return b;
    }

    // a row that turns down (and up again); the list is rebuilt after the press has finished with the button
    void Turn(string name, string text, int level, bool down, Action pressed)
    {
        var b = Row((down ? "\u25BE  " : "\u25B8  ") + text, level, () => BeginInvoke((Action)(() => { pressed(); FillRail(); })));
        b.Name = name; list.Controls.Add(b);
    }

    void Item(string text, int level, Action pressed)
    { var b = Row("     " + text, level, pressed); b.ForeColor = Theme.Ink; list.Controls.Add(b); }

    void Note(string text, int level)
    {
        var l = new Label(); l.Text = "     " + text; l.AutoSize = true; l.ForeColor = Theme.Dim; l.BackColor = Theme.Bg;
        l.Font = new Font("Segoe UI", 9f); l.Margin = new Padding(level * 14, 3, 0, 3); list.Controls.Add(l);
    }

    void Head(string key, string text) { Turn("head:" + key, text, 0, open == key, () => { open = open == key ? "" : key; openSub = ""; }); }
    void Sub(string key, string text) { Turn("sub:" + key, text, 1, openSub == key, () => { openSub = openSub == key ? "" : key; }); }

    System.Collections.ArrayList Rows(string key)
    {
        var rows = data != null && data.ContainsKey(key) ? data[key] as System.Collections.ArrayList : null;
        return rows ?? new System.Collections.ArrayList();
    }

    void Jobs(params string[] groups)
    {
        int shown = 0;
        foreach (var g in groups)
            foreach (Dictionary<string, object> j in Rows(g))
            {
                string id = Str(j, "id"); shown++;
                Item(Str(j, "title"), 1, () => Open(id));
            }
        if (shown == 0) Note("Nothing here.", 1);
    }

    static string Count(int n) { return n > 0 ? "  (" + n + ")" : ""; }

    void FillRail()
    {
        list.SuspendLayout();
        while (list.Controls.Count > 0) list.Controls[0].Dispose();
        Head("new", "New");
        if (open == "new")
        {
            Sub("site", "New site");
            if (openSub == "site")
            {
                Item("Standard HTML", 2, () => Build("plain"));
                Item("Joomla", 2, () => Build("joomla"));
                Item("WordPress", 2, () => NotYet("Building a new WordPress site"));
                Item("Shopify (coming)", 2, () => NotYet("Building a new Shopify site"));
                Note("More to come.", 2);
            }
        }
        Head("sites", "Existing sites");
        if (open == "sites")
        {
            int n = 0;
            foreach (Dictionary<string, object> one in Rows("sites"))
            {
                string name = Str(one, "name"), kind = Str(one, "kind"), key = "site" + (n++);
                Sub(key, name);
                if (openSub != key) continue;
                Item("Page", 2, () => Pick("page", kind, name));
                Item("Post", 2, () => Pick("post", kind, name));
                if (Str(one, "zoo") == "True" && kind == "joomla") Item("ZOO items", 2, () => Pick("zoo", kind, name));
                // the name each system's own back end uses
                string updates = kind == "joomla" ? "System updates" : "Site updates";
                Item(updates, 2, () => NotYet("Checking for " + updates.ToLowerInvariant()));
                Item("Other", 2, () => Pick("other", kind, name));
            }
            if (n == 0) Note("No sites yet.", 1);
            Item("Shopify (coming)", 1, () => NotYet("Shopify"));
            Item("+ Add a site", 1, AddSite);
        }
        int busy = Rows("running").Count + Rows("queued").Count, waiting = Rows("review").Count;
        Head("busy", "In progress" + Count(busy));
        if (open == "busy") Jobs("running", "queued");
        Head("review", "Waiting for your review" + Count(waiting));
        if (waiting > 0) list.Controls[list.Controls.Count - 1].ForeColor = Theme.Accent;
        if (open == "review") Jobs("review");
        Head("done", "Done");
        if (open == "done") Jobs("done");
        list.ResumeLayout();
    }

    // "Add a site": the kind by a button, then the address typed into the box. No password is asked for.
    void AddSite()
    {
        Pick("", "", "");
        Say("What kind of site is it?", false);
        Choices(On("Joomla", () => AskAddress("joomla")), On("WordPress", () => AskAddress("wordpress")),
                On("Standard HTML", () => AskAddress("html")));
    }

    void AskAddress(string kind)
    {
        want = "address"; siteKind = kind; siteName = "";
        askLabel.Text = "The site's web address:";
        Say("What's its web address? For example mysite.com. Leave out any password.", false);
        box.Focus();
    }

    void SaveSite(string address)
    {
        Ask("chat-add-site", Json(new Dictionary<string, object> { { "kind", siteKind }, { "address", address } }), r =>
        {
            send.Enabled = true;
            if (Str(r, "error") != "") { Say(Str(r, "error"), false); return; }     // still asking: type it again
            Pick("", "", "");
            Say(Str(r, "say"), false);
            lastJobs = ""; RefreshJobs();
        });
    }

    // a row under a site was picked: the next thing typed is about that
    void Pick(string what, string kind, string name)
    {
        want = what == "other" ? "" : what; siteKind = kind; siteName = name;
        askLabel.Text = what == "" ? AskPlain : (what == "page" ? "New page for " : what == "post" ? "New post for " :
                        what == "zoo" ? "New ZOO items for " : "Anything about ") + name + ": what should it be?";
        if (what == "") return;
        Say(what == "page" ? "What should the page be about?" : what == "post" ? "What should the post be about?" :
            what == "zoo" ? "Which patterns or products are the new ZOO items for?" : "Tell me what you want done, in your own words.", false);
        box.Focus();
    }

    void NotYet(string what) { Pick("", "", ""); Say(what + " is coming. It isn't built yet.", false); }

    void Build(string type)
    {
        using (var d = new SiteBuildForm(type)) d.ShowDialog(owner);
        RefreshJobs();
    }

}
#endif

class FirestarterForm : Form
{
    static Color Bg { get { return Theme.Bg; } }
    static Color Ink { get { return Theme.Ink; } }
    static Color Dim { get { return Theme.Dim; } }
    static Color Ember { get { return Theme.Accent; } }
    static Color Gold { get { return Theme.Gold; } }
    static Color PurpleFill { get { return Theme.Fill; } }
    static Color PurpleLine { get { return Theme.Line; } }

    readonly Label title = new Label(), state = new Label(), task = new Label(), queue = new Label(), game = new Label();
    readonly List<ComboBox> boxes = new List<ComboBox>();
    Button codeChat;
#if SMITHY
    readonly ComboBox provider = new ComboBox();
    readonly List<string> providerNames = new List<string>();
    Label cloudLine;
    Button plansButton;
    bool loadingCloud;
    int cloudTicks;
#endif
#if !SMITHY
    Button siteJoomla, siteWp;
    Label siteSummary;
#endif
    bool checkingPage;
    int pageMisses = 2;
    readonly System.Windows.Forms.Timer timer = new System.Windows.Forms.Timer();
    Process worker;
    bool loadingModels, stopping;
    string runningTask = "";   // the task the worker is on now ("" = none), for the Close button's question
    string askedOut = "";      // the task already asked about free tokens (worker_cloud.Chain)
    string seenSeeMe = "";     // the last "See me" check-in shown (its ts), so each one shows once
    string stuckAsked = "";    // the frozen heartbeat already asked about (its updated_ts), so each freeze asks once
    ProgressForm progress;     // the live steps window (one at a time)

    Control cur;                                   // the group the next rows and buttons go into

    Label Heading(string text)
    {
        var h = new Label(); h.Text = text; h.ForeColor = Ember; h.Font = new Font("Segoe UI Semibold", 10f);
        h.SetBounds(22, 2, 370, 22);
        return h;
    }

#if !SMITHY
    // "Version X  .  Check for updates" under the theme buttons: asks Firestarter's GitHub releases (worker.py update-check)
    // and says in plain words what it found. It only looks; downloading and replacing files is the next stage.
    Control UpdateLink()
    {
        var b = new Button(); b.Name = "checkUpdates"; b.Text = "Check for updates"; b.SetBounds(194, 33, 206, 22);
        b.Font = new Font("Segoe UI", 8.5f); b.FlatStyle = FlatStyle.Flat; b.BackColor = Bg; b.ForeColor = Dim;
        b.FlatAppearance.BorderSize = 0; b.FlatAppearance.MouseOverBackColor = Theme.Hover; b.UseVisualStyleBackColor = false;
        b.TextAlign = ContentAlignment.MiddleLeft;
        Load += (s, e) => ThreadPool.QueueUserWorkItem(_ =>
        {
            string v = "";
            try
            {
                var j = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(FirestarterApp.Run("version"));
                if (j != null && j.ContainsKey("version")) v = Convert.ToString(j["version"]);
            }
            catch { }
            if (v != "") try { BeginInvoke((Action)(() => b.Text = "Version " + v + "  \u00b7  Check for updates")); } catch { }
        });
        Load += (s, e) => BeginInvoke((Action)ShowLastUpdate);
        bool busy = false;
        b.Click += (s, e) =>
        {
            if (busy) return;
            busy = true; string was = b.Text; b.Text = "Checking\u2026";
            ThreadPool.QueueUserWorkItem(_ =>
            {
                Dictionary<string, object> r = null;
                try { r = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(FirestarterApp.Run("update-check")); } catch { }
                try { BeginInvoke((Action)(() => { busy = false; b.Text = was; ShowUpdate(r, b); })); } catch { }
            });
        };
        return b;
    }

    // The words for a check's answer, and whether the person can be offered the install (a newer release with a download and
    // a checksum). Plain text, so a test can read it without a dialog.
    string UpdateText(Dictionary<string, object> r, out bool canInstall)
    {
        canInstall = false;
        if (r == null) return "Couldn't check for updates just now. Try again later.";
        if (r.ContainsKey("error")) return Convert.ToString(r["error"]);
        if (r.ContainsKey("newer") && r["newer"] is bool && (bool)r["newer"])
        {
            string text = "A newer version is out: " + r["latest"] + " (you have " + r["installed"] + ").";
            string notes = r.ContainsKey("notes") ? Convert.ToString(r["notes"]) : "";
            if (notes != "") text += "\n\nWhat's new:\n" + notes;
            canInstall = r.ContainsKey("asset") && Convert.ToString(r["asset"]) != "" && r.ContainsKey("sha256") && Convert.ToString(r["sha256"]) != "";
            return text + (canInstall
                ? "\n\nInstall it now? Firestarter will close, update and open again. Your settings, keys and sites are kept, and the old files are backed up first."
                : "\n\nThis release can't be installed from here (it has no download or checksum). Nothing has been changed on your PC.");
        }
        return "You have the newest version (" + (r.ContainsKey("installed") ? Convert.ToString(r["installed"]) : "") + "). Nothing to update.";
    }

    void ShowUpdate(Dictionary<string, object> r, Button b)
    {
        bool can;
        string text = UpdateText(r, out can);
        if (!can) { ThemedBox.Show(this, text, "Firestarter: updates", MessageBoxButtons.OK, MessageBoxIcon.None); return; }
        // Escape, X and Alt+F4 mean No; Enter presses No too (default button)
        if (ThemedBox.Show(this, text, "Firestarter: updates", MessageBoxButtons.YesNo, MessageBoxIcon.None, MessageBoxDefaultButton.Button2) == DialogResult.Yes)
            StartUpdate(b, false);
    }

    // download, check and unpack (worker.py update-fetch); nothing in the install changes until Firestarter has closed
    void StartUpdate(Button b, bool allowUnchecked)
    {
        string was = b.Text; b.Text = "Downloading\u2026"; b.Enabled = false;
        ThreadPool.QueueUserWorkItem(_ =>
        {
            Dictionary<string, object> r = null;
            try { r = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(FirestarterApp.Run("update-fetch" + (allowUnchecked ? " --allow-unchecked" : ""))); } catch { }
            try { BeginInvoke((Action)(() => { b.Enabled = true; b.Text = was; AfterFetch(b, r); })); } catch { }
        });
    }

    void AfterFetch(Button b, Dictionary<string, object> r)
    {
        string st = r != null && r.ContainsKey("status") ? Convert.ToString(r["status"]) : "";
        if (st == "needs-ok")
        {
            string why = r.ContainsKey("detail") ? Convert.ToString(r["detail"]) : "";
            if (ThemedBox.Show(this, "The download matches its checksum, but the virus scan couldn't check it: " + why + "\n\nInstall it anyway?",
                               "Firestarter: updates", MessageBoxButtons.YesNo, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) == DialogResult.Yes)
                StartUpdate(b, true);
            return;
        }
        if (st != "ready")
        {
            string why = r != null && r.ContainsKey("error") ? Convert.ToString(r["error"])
                       : st == "current" ? "You already have the newest version." : "The update didn't download. Nothing was changed.";
            ThemedBox.Show(this, why, "Firestarter: updates", MessageBoxButtons.OK, MessageBoxIcon.None);
            return;
        }
        // ready: start the helper (it waits for this window to close, replaces the program files, opens Firestarter again), then close
        try
        {
            var psi = new ProcessStartInfo(FirestarterApp.Py, FirestarterApp.Script + " update-finish " + Convert.ToString(r["version"]) + " " + Process.GetCurrentProcess().Id);
            psi.WorkingDirectory = FirestarterApp.AgentDir; psi.UseShellExecute = false; psi.CreateNoWindow = true;
            Process.Start(psi);
        }
        catch
        {
            ThemedBox.Show(this, "The update couldn't be started. Nothing was changed.", "Firestarter: updates", MessageBoxButtons.OK, MessageBoxIcon.None);
            return;
        }
        Close();
    }

    // the result of the last update, said once on the next start (updates\last-update.json, written by update_apply.finish)
    string LastUpdateText()
    {
        try
        {
            string f = Path.Combine(FirestarterApp.AgentDir, "updates", "last-update.json");
            if (!File.Exists(f)) return "";
            var ser = new JavaScriptSerializer();
            var j = ser.Deserialize<Dictionary<string, object>>(File.ReadAllText(f));
            if (j == null || !j.ContainsKey("message") || (j.ContainsKey("shown") && j["shown"] is bool && (bool)j["shown"])) return "";
            j["shown"] = true;
            File.WriteAllText(f, ser.Serialize(j));
            return Convert.ToString(j["message"]);
        }
        catch { return ""; }
    }

    void ShowLastUpdate()
    {
        string text = LastUpdateText();
        if (text != "") ThemedBox.Show(this, text, "Firestarter: updates", MessageBoxButtons.OK, MessageBoxIcon.None);
    }

#endif

    // Dark / Light / Computer (follows Windows), top right of the title block. One click recolours every open window.
    Control ThemeSwitch()
    {
        var p = new Panel(); p.SetBounds(194, 3, 206, 28); p.BackColor = Bg;
        var tips = new ToolTip();
        var buttons = new Dictionary<ThemeMode, Button>();
        Action mark = () => { foreach (var kv in buttons) kv.Value.FlatAppearance.BorderColor = kv.Key == Theme.Mode ? Theme.Accent : PurpleLine; };
        int x = 0;
        foreach (ThemeMode m in new[] { ThemeMode.Dark, ThemeMode.Light, ThemeMode.Computer })
        {
            var b = new Button(); b.Text = m.ToString(); int w = m == ThemeMode.Computer ? 84 : 58;
            b.SetBounds(x, 0, w, 28); x += w + 3; b.Font = new Font("Segoe UI", 9f);
            b.FlatStyle = FlatStyle.Flat; b.BackColor = PurpleFill; b.ForeColor = Ink;
            b.FlatAppearance.MouseOverBackColor = Theme.Hover; b.UseVisualStyleBackColor = false;
            tips.SetToolTip(b, m == ThemeMode.Computer ? "Follow the Windows setting for apps (dark or light)"
                                                       : m == ThemeMode.Dark ? "Dark colours" : "Light colours");
            var mode = m; b.Click += (s, e) => Theme.Set(mode);
            buttons[m] = b; p.Controls.Add(b);
        }
        mark();
        Theme.Changed += mark;
        return p;
    }

#if !SMITHY
    ChatView chat;
    FlowLayoutPanel settingsFlow;
    Panel backBar;

    // the front (requests) or everything else (Settings)
    public void ShowSettings(bool on)
    {
        settingsFlow.Visible = on; backBar.Visible = on; chat.Visible = !on;
    }

    public void CheckForUpdates()
    {
        ShowSettings(true);
        var found = Controls.Find("checkUpdates", true);
        if (found.Length > 0) ((Button)found[0]).PerformClick();
    }
#endif

    public FirestarterForm()
    {
        Text = FirestarterApp.Name;
        try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }
        FormBorderStyle = FormBorderStyle.FixedSingle;
        MaximizeBox = false;
        StartPosition = FormStartPosition.CenterScreen;
#if SMITHY
        ClientSize = new Size(860, 440);
#else
        ClientSize = new Size(1000, 620);               // the job list and the conversation
#endif
        // the two groups side by side (they need about 820), not the whole screen's width (WindowFit keeps it on the screen)
        BackColor = Bg; ForeColor = Ink;
        Font = new Font("Segoe UI", 10f);
        AutoAnchor.Fit(this, false);                    // the main window: sizable and can maximize
        // AutoAnchor.Fit makes the opening size the smallest size; this window may shrink to one narrow, scrolling column
        Load += (s, e) => MinimumSize = new Size(450 + Width - ClientSize.Width, 300 + Height - ClientSize.Height);

        // the title and the four status lines on top, left-justified; under them two groups in a wrapping, scrolling
        // area: wide enough for both, they sit side by side (landscape); narrower, the second drops under the first
        // the header is a strip across the top: the title and its sub-line on the left, the status lines spread out
        // to the right of them in a row (they wrap under the title only when the window is narrow)
        var head = new FlowLayoutPanel(); head.Dock = DockStyle.Top; head.AutoSize = true;
        head.AutoSizeMode = AutoSizeMode.GrowAndShrink; head.WrapContents = true; head.FlowDirection = FlowDirection.LeftToRight;
        head.Padding = new Padding(10, 6, 10, 6); head.BackColor = Bg;
        var titleBlock = new Panel(); titleBlock.Size = new Size(400, 58); titleBlock.Margin = new Padding(0); titleBlock.BackColor = Bg;
        var flow = new FlowLayoutPanel(); flow.Dock = DockStyle.Fill; flow.AutoScroll = true; flow.WrapContents = true;
        flow.FlowDirection = FlowDirection.LeftToRight; flow.BackColor = Bg; flow.Padding = new Padding(4, 2, 4, 4);
        var g1 = new Panel(); g1.Width = 400; g1.Margin = new Padding(2); g1.BackColor = Bg;
        var g2 = new Panel(); g2.Width = 400; g2.Margin = new Padding(2); g2.BackColor = Bg;
        title.Text = FirestarterApp.Title;
        title.Font = new Font("Segoe UI Semibold", 14f);
        title.ForeColor = Ember;
        title.SetBounds(10, 4, 182, 28);     // ends before the theme buttons (x 194) and above the sub-line
        Label sub = new Label();
        sub.Text = FirestarterApp.Sub;
        sub.ForeColor = Dim; sub.SetBounds(12, 32, 180, 20);
        titleBlock.Controls.Add(title); titleBlock.Controls.Add(sub);
        titleBlock.Controls.Add(ThemeSwitch());
#if !SMITHY
        titleBlock.Controls.Add(UpdateLink());
#endif
        head.Controls.Add(titleBlock);

        // the four status lines in a 2 x 2 grid to the right of the title (one strip about as tall as the title)
        var stat = new TableLayoutPanel(); stat.AutoSize = true; stat.AutoSizeMode = AutoSizeMode.GrowAndShrink;
        stat.ColumnCount = 2; stat.RowCount = 2; stat.Margin = new Padding(14, 4, 0, 0); stat.BackColor = Bg;
        var cells = new[] { state, task, queue, game };
        for (int i = 0; i < 4; i++)
        {
            cells[i].AutoSize = true; cells[i].MaximumSize = new Size(300, 0); cells[i].Margin = new Padding(0, 0, 18, 6);
            stat.Controls.Add(cells[i], i % 2, i / 2);
        }
        head.Controls.Add(stat);

        cur = g1;
        g1.Controls.Add(Heading("Models and site"));
        int y2 = 28;
        foreach (var t in FirestarterApp.Tiers) { var box = new ComboBox(); boxes.Add(box); AddModelRow(t[0], box, t[1], y2); y2 += 36; }
#if SMITHY
        // which model provider the next tasks use (smithy.json cloud.default; worker_cloud.py).
        // Only providers already turned on (in Providers..., with a key) are offered here.
        AddProviderRow(y2); y2 += 36;
        cloudLine = new Label(); cloudLine.ForeColor = Dim; cloudLine.SetBounds(150, y2, 250, 22);
        cur.Controls.Add(cloudLine); y2 += 26;
        var providersButton = MakeButton("Providers…", 150, y2, 250);
        providersButton.Click += (s, e) => { using (var d = new ProvidersForm()) d.ShowDialog(this); LoadCloud(); };
        y2 += 38;
#endif
#if !SMITHY
        // which kind of website the next tasks are written for (worker.json "site"); Site setup...
        // holds that site's answers and extensions (worker.json "sites", site_profiles.json)
        var siteLabel = new Label(); siteLabel.Text = "Site"; siteLabel.ForeColor = Dim; siteLabel.SetBounds(22, y2 + 6, 120, 22);
        cur.Controls.Add(siteLabel);
        siteJoomla = MakeButton("Joomla", 150, y2, 122);
        siteWp = MakeButton("WordPress", 278, y2, 122);
        siteJoomla.Click += (s, e) => SetSite("joomla");
        siteWp.Click += (s, e) => SetSite("wordpress");
        y2 += 36;
        var setupButton = MakeButton("Site setup\u2026", 150, y2, 250);
        setupButton.Click += (s, e) => OpenSetup();
        y2 += 36;
        siteSummary = new Label();
        siteSummary.ForeColor = Dim; siteSummary.SetBounds(150, y2, 250, 40);
        cur.Controls.Add(siteSummary);
        y2 += 44;
#endif

        g1.Height = y2 + 8;
        cur = g2;
        g2.Controls.Add(Heading("Tools"));
        int gy = 28;

        var get = MakeButton("Get models…", 22, gy + 6, 378);
        get.Click += (s, e) => { using (var d = new DownloaderForm()) d.ShowDialog(this); LoadModels(); };
        var logButton = MakeButton("Work log", 22, gy + 44, 184);
        logButton.Click += (s, e) => OpenWorkLog();
        // each step of the running task, live, in a small window to keep in a corner
        var progressButton = MakeButton("Progress", 216, gy + 44, 184);
        progressButton.Click += (s, e) =>
        {
            if (progress == null || progress.IsDisposed) { progress = new ProgressForm(); progress.Show(this); }
            else { progress.WindowState = FormWindowState.Normal; progress.Activate(); }
        };
#if SMITHY
        // Othos's code chat: needs Othos's page server (port 3000), so it's off until Othos runs
        codeChat = MakeButton("Code chat", 22, gy + 82, 378);
        codeChat.Enabled = false;
        codeChat.Click += (s, e) => FirestarterApp.OpenPage("http://127.0.0.1:3000/code");
        // a build's plan, for the user's yes, no, or answers (PlanForm)
        plansButton = MakeButton("Plans…", 22, gy + 120, 378);
        plansButton.Click += (s, e) => LoadPlans(true);
        // close The Smithy and its worker, the same as the window's X (Nov 16, the user: there was no Close button)
        var closeButton = MakeButton("Close The Smithy", 22, gy + 158, 378);
        closeButton.Click += (s, e) => AskClose();
#else
        var wpButton = MakeButton("WordPress drafts\u2026", 22, gy + 82, 378);
        wpButton.Click += (s, e) => { using (var d = new WordPressForm()) d.ShowDialog(this); };
        var zooButton = MakeButton("ZOO items\u2026", 22, gy + 120, 378);
        zooButton.Click += (s, e) => { using (var d = new ZooForm()) d.ShowDialog(this); };
        var pcButton = MakeButton("Check my PC\u2026", 22, gy + 158, 378);
        pcButton.Click += (s, e) => CheckPc();
        // other model providers (shared window; worker.json "cloud"; off until one is turned on).
        // No restart needed: the worker reads its settings and keys again at each task.
        var provButton = MakeButton("Providers…", 22, gy + 196, 378);
        provButton.Click += (s, e) => { using (var d = new ProvidersForm()) d.ShowDialog(this); };
        // a new site, built on this PC after a plan and a yes (site_builds.py; the user, Nov 16)
        var buildButton = MakeButton("New site build…", 22, gy + 234, 378);
        buildButton.Click += (s, e) => { using (var d = new SiteBuildForm()) d.ShowDialog(this); };
        // the hosting over SFTP, read-only for now (site_sftp.py; proposal step 3, Dec 11 2026)
        var sftpButton = MakeButton("Hosting (SFTP, FTPS)…", 22, gy + 272, 378);
        sftpButton.Click += (s, e) => { using (var d = new SftpForm()) d.ShowDialog(this); };
        cur = g1;
        // Firestarter's own passwords and keys (site_vault.py): in the first column, right above Close (the user, Dec 10 2026:
        // "above the close Firestarter button"), on the same row as "New site build..."
        var vaultButton = MakeButton("Passwords and keys…", 150, gy + 234, 250);
        vaultButton.Click += (s, e) => { using (var d = new VaultForm()) d.ShowDialog(this); };
        // Close Firestarter and its worker, the same as the window's X: in the first column, low down, with clear space
        // above it (the user, Nov 21)
        var closeFs = MakeButton("Close " + FirestarterApp.Name, 150, gy + 272, 250);
        closeFs.Click += (s, e) => AskClose();
        closeFs.FlatAppearance.BorderColor = Ember; closeFs.FlatAppearance.BorderSize = 2;   // the headings' orange, so it stands out
        g1.Height = gy + 272 + 40;
#endif

#if SMITHY
        g2.Height = gy + 158 + 40;
#else
        g2.Height = gy + 272 + 40;
#endif
        flow.Controls.Add(g1); flow.Controls.Add(g2);
        // the app minimizes itself on start (it lives on the taskbar), so the area is first measured while it is tiny and
        // the groups look stacked; after the window is restored the scroll bar can stay, though everything fits. After each
        // resize: measure again, and if everything fits but the scroll bar shows, turn the scrolling off and on to reset it.
        SizeChanged += (s, e) =>
        {
            if (WindowState == FormWindowState.Minimized || !IsHandleCreated) return;
            BeginInvoke((Action)(() =>
            {
                flow.PerformLayout();
                int need = 0;
                foreach (Control g in flow.Controls) need = Math.Max(need, g.Bottom + g.Margin.Bottom + flow.Padding.Bottom);
                if (flow.VerticalScroll.Visible && need <= flow.ClientSize.Height) { flow.AutoScroll = false; flow.AutoScroll = true; }
            }));
        };
#if SMITHY
        Controls.Add(flow); Controls.Add(head);   // the top part is added last, so it docks first
#else
        chat = new ChatView(this); chat.Name = "home"; chat.Dock = DockStyle.Fill;
        backBar = new Panel(); backBar.Dock = DockStyle.Bottom; backBar.Height = 38; backBar.BackColor = Bg;
        var back = new Button(); back.Name = "back"; back.Text = "\u2190  Back to requests"; back.SetBounds(16, 4, 180, 30);
        back.FlatStyle = FlatStyle.Flat; back.BackColor = PurpleFill; back.ForeColor = Ink; back.FlatAppearance.BorderColor = Ember;
        back.FlatAppearance.MouseOverBackColor = Theme.Hover; back.UseVisualStyleBackColor = false;
        back.Click += (s, e) => ShowSettings(false);
        backBar.Controls.Add(back);
        settingsFlow = flow;
        Controls.Add(chat); Controls.Add(flow); Controls.Add(backBar); Controls.Add(head);   // the top part docks first
        ShowSettings(false);
#endif

        timer.Interval = 2000;
        timer.Tick += (s, e) => RefreshStatus();
    }

    Button MakeButton(string text, int x, int y, int w)
    {
        var b = new Button();
        b.Text = text; b.SetBounds(x, y, w, 32);
        b.FlatStyle = FlatStyle.Flat;
        b.FlatAppearance.BorderColor = PurpleLine;
        b.FlatAppearance.MouseOverBackColor = Theme.Hover;
        b.BackColor = PurpleFill; b.ForeColor = Ink;
        cur.Controls.Add(b);
        return b;
    }

    // the Close button's answer (both apps): when a task is running it asks first, in the themed box (Escape and X mean No)
    void AskClose()
    {
        if (runningTask != "" && ThemedBox.Show(this, "Task " + runningTask + " is running. Close " + FirestarterApp.Name + "? " +
                "The task stops here and goes back in the queue; it picks up where it left off when " + FirestarterApp.Name +
                " starts again.", Text, MessageBoxButtons.YesNo, MessageBoxIcon.Question) != DialogResult.Yes)
            return;
        Close();
    }

    // workers\<Name>.md, rewritten from the queue first so it's current
    void OpenWorkLog()
    {
        ThreadPool.QueueUserWorkItem(_ =>
        {
            FirestarterApp.Run("log");
            string path = Path.Combine(FirestarterApp.AgentDir, "workers", FirestarterApp.WorkLog);
            string npp = @"C:\Program Files\Notepad++\notepad++.exe";
            try { Process.Start(File.Exists(npp) ? npp : "explorer.exe", "\"" + path + "\""); } catch { }
        });
    }

    void AddModelRow(string label, ComboBox box, string tier, int y)
    {
        var l = new Label(); l.Text = label; l.ForeColor = Dim; l.SetBounds(22, y + 4, 120, 22); cur.Controls.Add(l);
        box.SetBounds(150, y, 250, 28);
        box.DropDownStyle = ComboBoxStyle.DropDownList;
        box.FlatStyle = FlatStyle.Flat;
        box.BackColor = PurpleFill; box.ForeColor = Ink;
        // drawn by hand: Windows ignores BackColor on this kind of drop-down and paints it white
        box.DrawMode = DrawMode.OwnerDrawFixed;
        box.ItemHeight = 22;
        box.DrawItem += (s, e) =>
        {
            bool sel = (e.State & DrawItemState.Selected) != 0 && (e.State & DrawItemState.ComboBoxEdit) == 0;
            using (var bg = new SolidBrush(sel ? PurpleLine : PurpleFill)) e.Graphics.FillRectangle(bg, e.Bounds);
            if (e.Index >= 0)
                TextRenderer.DrawText(e.Graphics, box.Items[e.Index].ToString(), box.Font,
                    new Rectangle(e.Bounds.X + 4, e.Bounds.Y, e.Bounds.Width - 4, e.Bounds.Height), Ink,
                    TextFormatFlags.VerticalCenter | TextFormatFlags.Left);
        };
        box.SelectedIndexChanged += (s, e) =>
        {
            if (loadingModels || box.SelectedItem == null) return;
            string name = box.SelectedItem.ToString();
            ThreadPool.QueueUserWorkItem(_ => FirestarterApp.Run("set-model " + tier + " \"" + name + "\""));
        };
        cur.Controls.Add(box);
    }

#if SMITHY
    void AddProviderRow(int y)
    {
        var l = new Label(); l.Text = "Provider"; l.ForeColor = Dim; l.SetBounds(22, y + 4, 120, 22); cur.Controls.Add(l);
        provider.SetBounds(150, y, 250, 28);
        provider.DropDownStyle = ComboBoxStyle.DropDownList;
        provider.FlatStyle = FlatStyle.Flat;
        provider.BackColor = PurpleFill; provider.ForeColor = Ink;
        provider.DrawMode = DrawMode.OwnerDrawFixed;       // as the model row: Windows paints it white otherwise
        provider.ItemHeight = 22;
        provider.DrawItem += (s, e) =>
        {
            bool sel = (e.State & DrawItemState.Selected) != 0 && (e.State & DrawItemState.ComboBoxEdit) == 0;
            using (var bg = new SolidBrush(sel ? PurpleLine : PurpleFill)) e.Graphics.FillRectangle(bg, e.Bounds);
            if (e.Index >= 0)
                TextRenderer.DrawText(e.Graphics, provider.Items[e.Index].ToString(), provider.Font,
                    new Rectangle(e.Bounds.X + 4, e.Bounds.Y, e.Bounds.Width - 4, e.Bounds.Height), Ink,
                    TextFormatFlags.VerticalCenter | TextFormatFlags.Left);
        };
        provider.SelectedIndexChanged += (s, e) =>
        {
            if (loadingCloud || provider.SelectedIndex < 0) return;
            string name = providerNames[provider.SelectedIndex];
            ThreadPool.QueueUserWorkItem(_ => { FirestarterApp.Run("set-provider " + name); LoadCloud(); });
        };
        cur.Controls.Add(provider);
    }

    // a build's plan waiting for the user's answer (smithy_jobs.run_proposal): opened by itself once per plan,
    // or from the Plans button. Checked every 30 seconds, with the cloud line.
    readonly HashSet<string> shownPlans = new HashSet<string>();
    bool loadingPlans;

    void LoadPlans(bool openAll)
    {
        if (loadingPlans) return;
        loadingPlans = true;
        ThreadPool.QueueUserWorkItem(_ =>
        {
            System.Collections.ArrayList list = null;
            try { list = new JavaScriptSerializer().Deserialize<System.Collections.ArrayList>(FirestarterApp.Run("plans")); } catch { }
            try { BeginInvoke((Action)(() => { loadingPlans = false; ShowPlans(list, openAll); })); } catch { loadingPlans = false; }
        });
    }

    void ShowPlans(System.Collections.ArrayList list, bool openAll)
    {
        int n = list != null ? list.Count : 0;
        plansButton.Text = n > 0 ? "Plans waiting for you (" + n + ")…" : "Plans…";
        plansButton.FlatAppearance.BorderColor = n > 0 ? Ember : PurpleLine;
        if (list == null || n == 0)
        {
            if (openAll) ThemedBox.Show(this, "No plan is waiting for your answer.", FirestarterApp.Name);
            return;
        }
        foreach (Dictionary<string, object> p in list)
        {
            string id = Get(p, "id");
            if (!openAll && shownPlans.Contains(id)) continue;
            shownPlans.Add(id);
            if (Application.OpenForms["plan-" + id] != null) { Application.OpenForms["plan-" + id].Activate(); continue; }
            var f = new PlanForm(id, Get(p, "title"), !openAll);   // opened by itself: no focus taken, steady title
            f.FormClosed += (s, e) => LoadPlans(false);
            // its own taskbar button (an owned window has none, and hides while The Smithy is minimized)
            f.Show();
            if (!openAll) break;                       // one at a time when it opens by itself
        }
    }

    // what's turned on, the default, and today's cloud use (smithy.py cloud)
    void LoadCloud()
    {
        ThreadPool.QueueUserWorkItem(_ =>
        {
            Dictionary<string, object> m = null;
            try { m = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(FirestarterApp.Run("cloud")); } catch { }
            try { BeginInvoke((Action)(() => FillCloud(m))); } catch { }
        });
    }

    void FillCloud(Dictionary<string, object> m)
    {
        loadingCloud = true;
        provider.Items.Clear(); providerNames.Clear();
        provider.Items.Add("Local (this PC)"); providerNames.Add("local");
        var ready = m != null && m.ContainsKey("ready") ? m["ready"] as System.Collections.ArrayList : null;
        if (ready != null)
            foreach (Dictionary<string, object> p in ready) { provider.Items.Add(Get(p, "label")); providerNames.Add(Get(p, "name")); }
        int i = providerNames.IndexOf(Get(m, "default"));
        provider.SelectedIndex = i >= 0 ? i : 0;
        loadingCloud = false;
        var today = m != null && m.ContainsKey("today") ? m["today"] as Dictionary<string, object> : null;
        long tokens = today != null ? Convert.ToInt64(today["tokens"]) : 0;
        double usd = today != null ? Convert.ToDouble(today["usd"]) : 0;
        if (m == null) cloudLine.Text = "Cloud: couldn't read the settings";
        else if (ready == null || ready.Count == 0) cloudLine.Text = "Cloud providers: off (see smithy.json)";
        else cloudLine.Text = "Cloud today: " + tokens.ToString("N0") + " tokens" + (usd > 0 ? ", $" + usd.ToString("0.00") : "");
        cloudLine.ForeColor = provider.SelectedIndex > 0 ? Gold : Dim;
    }

    protected override void OnActivated(EventArgs e)
    {
        base.OnActivated(e);
        LoadCloud();
    }
#endif

    protected override void OnShown(EventArgs e)
    {
        base.OnShown(e);
        StartWorker();
        LoadModels();
#if SMITHY
        LoadCloud();
#endif
#if !SMITHY
        LoadSite();
#endif
        RefreshStatus();
#if !SMITHY
        chat.RefreshJobs();
#endif
        timer.Start();
#if !SMITHY
        // asked once (here or in Othos): the file holds the specs, or the "No"
        if (!File.Exists(Path.Combine(FirestarterApp.AgentDir, @"state\system-specs.json"))) AskSpecs();
#endif
        WindowState = FormWindowState.Minimized;   // lives on the taskbar
    }

#if !SMITHY
    void AskSpecs()
    {
        var a = ThemedBox.Show(this,
            "May I check your current system specs, so I can best advise you of settings?\n\n" +
            "This reads your PC's hardware only. Nothing leaves this computer.\n\n" +
            "(No: you won't be asked again. Check my PC... does it any time.)",
            "Firestarter: first start", MessageBoxButtons.YesNo, MessageBoxIcon.Question);
        if (a == DialogResult.Yes) CheckPc();
        // only a real No is remembered; closing the box (X, Alt+F4) asks again next start
        else if (a == DialogResult.No) ThreadPool.QueueUserWorkItem(_ => FirestarterApp.Run("specs-decline"));
    }

    void CheckPc()
    {
        bool applied;
        using (var d = new SpecsForm()) { d.ShowDialog(this); applied = d.Applied; }
        if (applied) RestartWorker();
    }

    // worker.json is read when the worker starts: start it again (a running task goes back in the queue)
    void RestartWorker()
    {
        try
        {
            if (worker != null && !worker.HasExited)
            {
                var k = new ProcessStartInfo("taskkill", "/PID " + worker.Id + " /T /F");
                k.CreateNoWindow = true; k.UseShellExecute = false;
                Process.Start(k).WaitForExit(15000);
            }
        }
        catch { }
        StartWorker();
        LoadModels();
    }
#endif

    // The worker's own notes, written while it's idle (smithy_jobs / worker.py on_idle, Nov 20):
    //  - state\<name>-restart-needed.txt: its code changed since it started, so it's restarted here, only while
    //    it has nothing running or queued, and at most once for each change of the file
    //  - state\<name>-finished.txt: the runs that ended in the last day; each new line is said once, in the
    //    app's own colours, with the result one click away
#if SMITHY
    const string NotesName = "smithy";
#else
    const string NotesName = "firestarter";
#endif
    int noteTicks;                                 // the status ticks (every 2 seconds)
    DateTime restartedFor = DateTime.MinValue;     // the restart file's time last acted on
    HashSet<string> shownFinished;                 // the finished lines already said (null: not read yet)
    DateTime restartedAt = DateTime.MinValue;      // shown under the task line for a minute after

    void CheckWorkerNotes(string st, string tid, string queued)
    {
        string dir = Path.Combine(FirestarterApp.AgentDir, "state");
        string restartFile = Path.Combine(dir, NotesName + "-restart-needed.txt");
        try
        {
            if (st == "idle" && tid == "" && (queued == "" || queued == "0") && File.Exists(restartFile)
                && File.GetLastWriteTimeUtc(restartFile) > restartedFor)
            {
                restartedFor = File.GetLastWriteTimeUtc(restartFile);
                try
                {
                    if (worker != null && !worker.HasExited)
                    {
                        var k = new ProcessStartInfo("taskkill", "/PID " + worker.Id + " /T /F");
                        k.CreateNoWindow = true; k.UseShellExecute = false;
                        Process.Start(k).WaitForExit(15000);
                    }
                }
                catch { }
                StartWorker();
                restartedAt = DateTime.Now;
                return;
            }
        }
        catch { }
        string[] lines = new string[0];
        try
        {
            string finishedFile = Path.Combine(dir, NotesName + "-finished.txt");
            if (File.Exists(finishedFile)) lines = File.ReadAllLines(finishedFile);
        }
        catch { return; }
        if (shownFinished == null)
        {
            // the first read after the app starts only remembers them: a run that ended before is in the list already
            shownFinished = new HashSet<string>(lines);
            return;
        }
        foreach (string line in lines)
        {
            if (line.Trim() == "" || shownFinished.Contains(line)) continue;
            shownFinished.Add(line);
            string id = "";
            if (line.StartsWith("Task "))
                foreach (char c in line.Substring(5)) { if (char.IsDigit(c)) id += c; else break; }
            string text = line + (id != "" ? "\n\nOpen its result?" : "");
            BeginInvoke((Action)(() =>
            {
                var a = ThemedBox.Show(this, text, FirestarterApp.Name + ": a run ended",
                                       id != "" ? MessageBoxButtons.YesNo : MessageBoxButtons.OK, MessageBoxIcon.Information);
                if (a == DialogResult.Yes && id != "") OpenResult(id);
            }));
        }
    }

    void OpenResult(string id)
    {
        ThreadPool.QueueUserWorkItem(_ =>
        {
            string path = FirestarterApp.Run("result " + id).Trim();
            if (!File.Exists(path)) return;
            string npp = @"C:\Program Files\Notepad++\notepad++.exe";
            try { Process.Start(File.Exists(npp) ? npp : "explorer.exe", "\"" + path + "\""); } catch { }
        });
    }

    void StartWorker()
    {
        FirestarterApp.SaveOldLog();
        Directory.CreateDirectory(FirestarterApp.LogDir);
        var psi = new ProcessStartInfo("cmd.exe",
            "/s /c \"\"" + FirestarterApp.Py + "\" -u " + FirestarterApp.Script + " run > \"" +
            Path.Combine(FirestarterApp.LogDir, FirestarterApp.LogName + ".log") + "\" 2>&1\"");
        psi.WorkingDirectory = FirestarterApp.AgentDir;
        psi.UseShellExecute = false;
        psi.CreateNoWindow = true;
        psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
        worker = Process.Start(psi);
#if !SMITHY
        WorkerJob.Add(worker);
#endif
    }

    void LoadModels()
    {
        ThreadPool.QueueUserWorkItem(_ =>
        {
            Dictionary<string, object> m = null;
            try { m = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(FirestarterApp.Run("models")); } catch { }
            try { BeginInvoke((Action)(() => FillModels(m))); } catch { }
        });
    }

    void FillModels(Dictionary<string, object> m)
    {
        loadingModels = true;
        for (int i = 0; i < boxes.Count; i++)
        {
            var box = boxes[i];
            string tier = FirestarterApp.Tiers[i][1];
            box.Items.Clear();
            string current = m != null && m.ContainsKey(tier) ? Convert.ToString(m[tier]) : "";
            if (m != null && m.ContainsKey("available"))
                foreach (var name in (System.Collections.ArrayList)m["available"]) box.Items.Add(Convert.ToString(name));
            // the chosen model sits at the top of its list (the rest keep their order)
            if (current != "") { box.Items.Remove(current); box.Items.Insert(0, current); }
            box.SelectedItem = current;
        }
        loadingModels = false;
    }

#if !SMITHY
    void LoadSite()
    {
        ThreadPool.QueueUserWorkItem(_ =>
        {
            Dictionary<string, object> m = null;
            try { m = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(FirestarterApp.Run("site")); } catch { }
            if (m == null) return;
            string site = Get(m, "site"), summary = Get(m, "summary");
            try { BeginInvoke((Action)(() => ShowSite(site, summary))); } catch { }
        });
    }

    // re-read it when you come back to the window (it may have changed from the command line)
    protected override void OnActivated(EventArgs e)
    {
        base.OnActivated(e);
        if (siteJoomla != null) LoadSite();
    }

    string currentSite = "joomla";

    void SetSite(string site)
    {
        ShowSite(site, "");
        ThreadPool.QueueUserWorkItem(_ => { FirestarterApp.Run("set-site " + site); LoadSite(); });
    }

    void OpenSetup()
    {
        using (var d = new SiteSetupForm(currentSite)) d.ShowDialog(this);
        LoadSite();
    }

    // the chosen site is lit, with a one-line summary of its setup under Site setup...
    void ShowSite(string site, string summary)
    {
        bool wp = site == "wordpress";
        currentSite = wp ? "wordpress" : "joomla";
        foreach (var b in new[] { siteJoomla, siteWp })
        {
            bool on = b == (wp ? siteWp : siteJoomla);
            b.BackColor = on ? PurpleLine : PurpleFill;
            b.ForeColor = on ? Ember : Ink;
            b.Font = new Font(Font, on ? FontStyle.Bold : FontStyle.Regular);
        }
        if (summary != "") siteSummary.Text = summary;
    }
#endif

    // matches worker_engine FREEZE_MINUTES: the heartbeat comes every few seconds while a task runs
    const int FrozenMinutes = 20;

    void AskStuck(string tid, string title, int mins, string upd)
    {
        var a = ThemedBox.Show(this, FirestarterApp.Name + " has gone quiet: task " + tid +
            (title != "" ? " (" + title + ")" : "") + " hasn't moved for " + mins + " minutes, and no check-in came. " +
            "Something is stuck.\n\nRestart " + FirestarterApp.Name + "? The task goes back in the queue and carries on " +
            "from the files it had already written. Where it was stuck is kept in the log: after the restart, the newest " +
            FirestarterApp.LogName + " file in logs\\old (the lines after \"Timeout\").\n\nNo: leave it as it is.",
            FirestarterApp.Name + ": gone quiet", MessageBoxButtons.YesNo, MessageBoxIcon.Warning);
        if (a != DialogResult.Yes) return;
        // it may have come back while the question was open: then nothing is restarted
        try
        {
            var s = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(File.ReadAllText(FirestarterApp.StatusFile));
            if (Get(s, "updated_ts") != upd) return;
        }
        catch { }
        try
        {
            if (worker != null && !worker.HasExited)
            {
                var k = new ProcessStartInfo("taskkill", "/PID " + worker.Id + " /T /F");
                k.CreateNoWindow = true; k.UseShellExecute = false;
                Process.Start(k).WaitForExit(15000);
            }
        }
        catch { }
        StartWorker();
    }

    // every provider in the switch order is out of free tokens: the user's choice, asked once per task
    void AskOut(string tid, string title, string back)
    {
        var a = ThemedBox.Show(this, "Task " + tid + (title != "" ? " (" + title + ")" : "") + " has used up the free tokens " +
            "on every provider in the switch order. It's waiting, and nothing is lost.\n\n" +
            "Yes: finish it on this PC's model now (slower; nothing more is sent out).\n" +
            "No: wait, and it carries on by itself" + (back != "" ? " about " + back : "") + " when free tokens are back.",
            FirestarterApp.Name, MessageBoxButtons.YesNo, MessageBoxIcon.Question, MessageBoxDefaultButton.Button1,
            () => OutAnswered(tid));
        if (a == DialogResult.Cancel) return;           // answered by voice meanwhile: that answer stands
        string choice = a == DialogResult.Yes ? "local" : "wait";
        ThreadPool.QueueUserWorkItem(_ => FirestarterApp.Run("out-choice " + tid + " " + choice));
    }

    // the free-tokens question was answered somewhere else (voice), or the task isn't waiting any more
    static bool OutAnswered(string tid)
    {
        var s = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(File.ReadAllText(FirestarterApp.StatusFile));
        string st = s.ContainsKey("state") ? Convert.ToString(s["state"]) : "";
        string now = s.ContainsKey("task_id") ? Convert.ToString(s["task_id"]) : "";
        string choice = s.ContainsKey("out_choice") ? Convert.ToString(s["out_choice"]) : "";
        return st != "waiting for free tokens" || now != tid || choice != "";
    }

    static string Clock(string ts)
    {
        double t;
        if (!double.TryParse(ts, out t)) return "";   // Get() wrote it in this PC's own number format
        var when = new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc).AddSeconds(t).ToLocalTime();
        return when.Date == DateTime.Today ? when.ToString("h:mm tt") : when.ToString("ddd h:mm tt");
    }

    void RefreshStatus()
    {
        Dictionary<string, object> s = null;
        try { s = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(File.ReadAllText(FirestarterApp.StatusFile)); } catch { }
        double age = 999;
        if (s != null && s.ContainsKey("updated_ts"))
            age = (DateTime.UtcNow - new DateTime(1970, 1, 1)).TotalSeconds - Convert.ToDouble(s["updated_ts"]);
        bool alive = worker != null && !worker.HasExited && age < 20;
        string st = s != null && s.ContainsKey("state") ? Convert.ToString(s["state"]) : "";
        if (!alive)
        {
            state.Text = "\u25CB  Worker " + (worker != null && worker.HasExited ? "stopped: see logs\\" + FirestarterApp.LogName + ".log" : "starting\u2026");
            state.ForeColor = Gold;
        }
        else
        {
            string other = Get(s, "waiting_for_cpu");
            state.Text = "\u25CF  Worker " + st + (st == "waiting for the CPU" && other != "" ? " (" + other + " has it)"
                                                    : " (" + Get(s, "backend") + ", CPU only)");
            state.ForeColor = st == "paused" || st == "held back" || st == "waiting for the CPU" ||
                              st == "waiting for free tokens" ? Gold : Ember;
        }
        string tid = Get(s, "task_id");
        runningTask = alive ? tid : "";
#if !SMITHY
        chat.Status(tid + "|" + Get(s, "queued") + "|" + Get(s, "review"));
#endif
        string pct = Get(s, "progress") != "" ? " " + (int)(Convert.ToDouble(Get(s, "progress")) * 100) + "%" : "";
        string el = Get(s, "elapsed") != "" ? ", " + Get(s, "elapsed") + " s" : "";
        var paused = s != null && s.ContainsKey("paused_task") ? s["paused_task"] as Dictionary<string, object> : null;
        task.Text = alive && tid != "" ? "Task " + tid + ": " + (Get(s, "task_title") != "" ? Get(s, "task_title") : Get(s, "task_type")) +
                                         pct + el + " (" + Get(s, "model") + ", " + Get(s, "threads") + " threads)"
                  : alive && paused != null ? "Task " + Get(paused, "id") + " paused: " + Get(paused, "title")
                  : "No task running";
        if (alive && st == "waiting for free tokens" && tid != "")
        {
            string back = Clock(Get(s, "free_tokens_back_ts"));
            task.Text = "Task " + tid + " is waiting for free tokens" + (back != "" ? " (carries on about " + back + ")" : "");
            if (askedOut != tid && Get(s, "out_choice") == "")
            {
                askedOut = tid;
                string title = Get(s, "task_title");
                BeginInvoke((Action)(() => AskOut(tid, title, back)));
            }
        }
        // a long job's "See me" check-in (worker_engine, every see_me_minutes): shown once, only while it's fresh
        var sm = alive && s.ContainsKey("see_me") ? s["see_me"] as Dictionary<string, object> : null;
        if (sm != null && Get(sm, "ts") != "" && Get(sm, "ts") != seenSeeMe)
        {
            string ts = Get(sm, "ts"), text = Get(sm, "text");
            double t;
            bool fresh = double.TryParse(ts, out t) && (DateTime.UtcNow - new DateTime(1970, 1, 1)).TotalSeconds - t < 300;
            seenSeeMe = ts;
            if (fresh && text != "")
                BeginInvoke((Action)(() => ThemedBox.Show(this, text, FirestarterApp.Name + ": See me")));
        }
        // a frozen worker (Nov 20, task 68: no heartbeat and no check-in for 3 hours, and nothing said so): its program
        // is still there, a task was running, and the heartbeat stopped FrozenMinutes ago (the worker's own watchdog has
        // written where it's stuck to the log by then). Asked once per freeze.
        string upd = Get(s, "updated_ts");
        if (worker != null && !worker.HasExited && tid != "" && (st == "working" || st == "held back") &&
            age >= FrozenMinutes * 60 && upd != "" && upd != stuckAsked)
        {
            stuckAsked = upd;
            string title = Get(s, "task_title");
            int mins = (int)(age / 60);
            BeginInvoke((Action)(() => AskStuck(tid, title, mins, upd)));
        }
        queue.Text = "Queued: " + (alive ? Get(s, "queued") : "-") + "     Waiting for review: " + (alive ? Get(s, "review") : "-");
        string g = Get(s, "game");
        game.Text = alive && g != "" ? "Game: " + g : "No game running";
        game.ForeColor = alive && g != "" ? Gold : Dim;
        Text = alive ? FirestarterApp.Name + ": " + st : FirestarterApp.Name;
#if SMITHY
        if (++cloudTicks % 15 == 0) LoadCloud();        // today's cloud use, every 30 seconds
        if (alive && cloudTicks % 15 == 2) LoadPlans(false);   // a plan waiting for the user's answer
#endif
        if (alive && ++noteTicks % 15 == 7) CheckWorkerNotes(st, tid, Get(s, "queued"));   // restart; a run ended
        if (tid == "" && (DateTime.Now - restartedAt).TotalSeconds < 60)
            task.Text = FirestarterApp.Name + " restarted to use its updated code.";
        if (codeChat != null && !checkingPage)
        {
            checkingPage = true;
            ThreadPool.QueueUserWorkItem(_ =>
            {
                bool up = FirestarterApp.PortUp(3000);
                try { BeginInvoke((Action)(() => {
                    // off only after two misses in a row: the dev server is sometimes slow to answer
                    pageMisses = up ? 0 : pageMisses + 1;
                    bool on = pageMisses < 2;
                    codeChat.Enabled = on;
                    codeChat.Text = on ? "Code chat" : "Code chat (start Othos first)";
                    checkingPage = false;
                })); } catch { checkingPage = false; }
            });
        }
    }

    static string Get(Dictionary<string, object> s, string k)
    {
        return s != null && s.ContainsKey(k) && s[k] != null ? Convert.ToString(s[k]) : "";
    }

    protected override void OnFormClosing(FormClosingEventArgs e)
    {
        if (!stopping)
        {
            stopping = true;
            timer.Stop();
            Text = FirestarterApp.Name + ": stopping\u2026";
            Application.DoEvents();
            try
            {
                // stop the worker and anything it started (a running task goes back in the queue next time)
                if (worker != null && !worker.HasExited)
                {
                    var k = new ProcessStartInfo("taskkill", "/PID " + worker.Id + " /T /F");
                    k.CreateNoWindow = true; k.UseShellExecute = false;
                    Process.Start(k).WaitForExit(15000);
                }
            }
            catch { }
        }
        base.OnFormClosing(e);
    }
}

#if SMITHY
// "Plan" window: a build's plan waiting for the user's answer (smithy_jobs.run_proposal; the user, Nov 14: "read
// a prompt, ask for clarification where needed, create a plan offered with a yes/no prompt and make any
// adaptations for further user input"). Build it = yes; Send answers = a revised plan; Don't build = no
// (asked again first). Closing it (X, Escape, Alt+F4) answers nothing: the plan keeps waiting.
class PlanForm : Form
{
    static Color Bg { get { return Theme.Bg; } }
    static Color Ink { get { return Theme.Ink; } }
    static Color Dim { get { return Theme.Dim; } }
    static Color Field { get { return Theme.Field; } }
    static Color PurpleFill { get { return Theme.Fill; } }
    static Color PurpleLine { get { return Theme.Line; } }
    static Color PurpleHover { get { return Theme.Hover; } }
    readonly string id;
    readonly bool quiet;                                // opened by itself: no focus taken, its title says it waits
    readonly TextBox plan = new TextBox(), other = new TextBox();
    readonly Panel answers = new Panel();
    readonly List<TextBox> boxes = new List<TextBox>();
    readonly List<string> asked = new List<string>(), defaults = new List<string>();
    readonly Button build, buildWith, send, drop, later;
    readonly Label note = new Label();
    readonly System.Windows.Forms.Timer watch = new System.Windows.Forms.Timer();
    bool busy = true, checking, answered;

    protected override bool ShowWithoutActivation { get { return quiet; } }

    public PlanForm(string id, string title, bool quiet)
    {
        this.id = id; this.quiet = quiet;
        Name = "plan-" + id;
        Text = FirestarterApp.Name + ": plan for task " + id;
        try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }
        BackColor = Bg; ForeColor = Ink; Font = new Font("Segoe UI", 10f);
        StartPosition = FormStartPosition.CenterScreen;
        ClientSize = new Size(720, 680);                // the opening size, before the controls (WindowFit)

        var stripe = new Panel(); stripe.BackColor = Theme.Accent; stripe.SetBounds(0, 0, 6, 680);
        stripe.Anchor = AnchorStyles.Top | AnchorStyles.Bottom | AnchorStyles.Left;
        var head = new Label(); head.Text = "Task " + id + ": " + (title != "" ? title : "a build") + "\nNothing has been built yet.";
        head.ForeColor = Theme.Accent; head.SetBounds(24, 12, 676, 44);
        head.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;

        plan.Multiline = true; plan.ReadOnly = true; plan.ScrollBars = ScrollBars.Vertical; plan.WordWrap = true;
        plan.BackColor = Field; plan.ForeColor = Ink; plan.BorderStyle = BorderStyle.FixedSingle;
        plan.Text = "Loading the plan…";
        plan.SetBounds(24, 60, 676, 300);
        plan.Anchor = AnchorStyles.Top | AnchorStyles.Bottom | AnchorStyles.Left | AnchorStyles.Right;

        // one box per question, filled in with what it will do if not told; then any other changes
        var ask = new Label(); ask.Text = "Your answers (each is filled in with what The Smithy will do if you leave it):";
        ask.ForeColor = Dim; ask.SetBounds(24, 368, 676, 22);
        ask.Anchor = AnchorStyles.Bottom | AnchorStyles.Left | AnchorStyles.Right;
        answers.AutoScroll = true; answers.BackColor = Bg; answers.SetBounds(24, 392, 676, 168);
        answers.Anchor = AnchorStyles.Bottom | AnchorStyles.Left | AnchorStyles.Right;
        other.Multiline = true; other.AcceptsReturn = true; other.ScrollBars = ScrollBars.Vertical;
        other.BackColor = Field; other.ForeColor = Ink; other.BorderStyle = BorderStyle.FixedSingle;
        other.TextChanged += (s, e) => Enable();

        note.ForeColor = Dim; note.SetBounds(24, 650, 676, 24);
        note.Anchor = AnchorStyles.Bottom | AnchorStyles.Left | AnchorStyles.Right;
        build = MakeButton("Build it", 24, 104, true);
        buildWith = MakeButton("Build with these answers", 134, 196, false);
        send = MakeButton("Send for a new plan", 336, 160, false);
        drop = MakeButton("Don't build", 502, 100, false);
        later = MakeButton("Later", 608, 92, false);
        later.Anchor = AnchorStyles.Bottom | AnchorStyles.Right;
        build.Click += (s, e) => Answer("yes", false, "Building it…");
        buildWith.Click += (s, e) => Answer(Answers(), true, "Building it with your answers…");
        send.Click += (s, e) => Answer(Answers(), false, "Sending your answers for a new plan…");
        drop.Click += (s, e) =>
        {
            if (ThemedBox.Show(this, "Drop this plan? Task " + id + " won't be built.", FirestarterApp.Name,
                               MessageBoxButtons.YesNo, MessageBoxIcon.Question, MessageBoxDefaultButton.Button2) == DialogResult.Yes)
                Answer("no", false, "Dropping it…");
        };
        later.Click += (s, e) => Close();
        CancelButton = later;                            // Escape / X / Alt+F4: nothing answered, the plan keeps waiting
        foreach (Control c in new Control[] { head, plan, ask, answers, build, buildWith, send, drop, later, note, stripe }) Controls.Add(c);
        stripe.SendToBack();
        Enable();
        WindowFit.ApplyDialog(this, new Size(640, 520));
        Load += (s, e) => LoadPlan();
        // nothing on screen flashes (the owner's rule: flashing can trigger seizures). A window that opened by itself
        // says so in its title and taskbar button, steadily, until it's opened.
        if (quiet)
        {
            string plainTitle = Text;
            Text = "Waiting for you - " + plainTitle;
            Activated += (s, e) => Text = plainTitle;
        }
        // answered by voice (or in another window) meanwhile: say so, and nothing here can answer it twice
        // (Nov 14, suggestion 2). Checked every 10 seconds; the user's typing is left as it is.
        watch.Interval = 10000;
        watch.Tick += (s, e) => CheckStillWaiting();
        Shown += (s, e) => watch.Start();
        FormClosed += (s, e) => watch.Dispose();
        Resize += (s, e) => LayOutAnswers();
    }

    Button MakeButton(string text, int x, int w, bool main)
    {
        var b = new Button(); b.Text = text; b.SetBounds(x, 610, w, 34);
        b.FlatStyle = FlatStyle.Flat; b.BackColor = PurpleFill; b.ForeColor = Ink;
        b.FlatAppearance.BorderColor = main ? Theme.Accent : PurpleLine;
        b.FlatAppearance.MouseOverBackColor = PurpleHover;
        b.Anchor = AnchorStyles.Bottom | AnchorStyles.Left;
        return b;
    }

    // what the user changed, as one reply: each question whose box isn't its default, then the other changes
    string Answers()
    {
        var parts = new List<string>();
        for (int i = 0; i < boxes.Count; i++)
        {
            string a = boxes[i].Text.Trim();
            if (a != defaults[i].Trim()) parts.Add("Question " + (i + 1) + " (" + asked[i] + "): " + (a != "" ? a : "no answer"));
        }
        if (other.Text.Trim() != "") parts.Add("Other changes: " + other.Text.Trim());
        return string.Join("\n", parts.ToArray());
    }

    // Build it only with nothing changed (so answers are never lost); the answer buttons only with something changed
    void Enable()
    {
        bool changed = Answers() != "";
        build.Enabled = !busy && !changed; buildWith.Enabled = !busy && changed; send.Enabled = !busy && changed;
        drop.Enabled = !busy;
        foreach (var b in boxes) b.ReadOnly = busy;
        other.ReadOnly = busy;
        AcceptButton = changed ? null : build;           // Enter presses only the default button
    }

    void FillAnswers(System.Collections.ArrayList qs)
    {
        answers.Controls.Clear(); boxes.Clear(); asked.Clear(); defaults.Clear();
        if (qs != null)
            foreach (Dictionary<string, object> q in qs)
            {
                asked.Add(Convert.ToString(q["q"])); defaults.Add(q.ContainsKey("default") ? Convert.ToString(q["default"]) : "");
                var l = new Label(); l.Text = (asked.Count) + ". " + asked[asked.Count - 1]; l.ForeColor = Ink; l.AutoSize = true;
                var b = new TextBox(); b.Text = defaults[defaults.Count - 1]; b.BackColor = Field; b.ForeColor = Ink;
                b.BorderStyle = BorderStyle.FixedSingle;
                b.TextChanged += (s, e) => Enable();
                answers.Controls.Add(l); answers.Controls.Add(b); boxes.Add(b);
            }
        var ol = new Label(); ol.Text = boxes.Count > 0 ? "Other changes (optional):" : "Your answers or changes (leave empty to build it as it is):";
        ol.ForeColor = Dim; ol.AutoSize = true; ol.Name = "otherLabel";
        answers.Controls.Add(ol); answers.Controls.Add(other);
        LayOutAnswers();
    }

    // the rows follow the window's width (worked out again on every resize, never once at start-up)
    void LayOutAnswers()
    {
        int w = Math.Max(200, answers.ClientSize.Width - SystemInformation.VerticalScrollBarWidth - 4), y = 0;
        answers.AutoScrollPosition = new Point(0, 0);
        foreach (Control c in answers.Controls)
        {
            if (c is Label) { ((Label)c).MaximumSize = new Size(w, 0); c.Location = new Point(0, y); y += c.GetPreferredSize(new Size(w, 0)).Height + 2; }
            else if (c == other) { c.SetBounds(0, y, w, 64); y += 70; }
            else { c.SetBounds(0, y, w, 26); y += 32; }
        }
    }

    void LoadPlan()
    {
        ThreadPool.QueueUserWorkItem(_ =>
        {
            Dictionary<string, object> m = null;
            try { m = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(FirestarterApp.Run("plan " + id)); } catch { }
            try { BeginInvoke((Action)(() => {
                if (m == null) { plan.Text = "The plan couldn't be read."; FillAnswers(null); return; }
                plan.Text = Convert.ToString(m["text"]).Replace("\r\n", "\n").Replace("\n", "\r\n");
                plan.SelectionStart = 0; plan.SelectionLength = 0;
                FillAnswers(m.ContainsKey("questions") ? m["questions"] as System.Collections.ArrayList : null);
                bool waiting = m["waiting"] is bool && (bool)m["waiting"];
                busy = !waiting; Enable();
                note.Text = waiting ? Convert.ToString(m.ContainsKey("cost") ? m["cost"] : "") : "This plan was already answered.";
            })); } catch { }
        });
    }

    void CheckStillWaiting()
    {
        if (checking || answered || (busy && note.Text != "")) return;   // not while its own answer is being sent
        checking = true;
        ThreadPool.QueueUserWorkItem(_ =>
        {
            Dictionary<string, object> m = null;
            try { m = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(FirestarterApp.Run("plan " + id)); } catch { }
            try { BeginInvoke((Action)(() => {
                checking = false;
                if (m == null || (m["waiting"] is bool && (bool)m["waiting"])) return;
                answered = true; watch.Stop(); busy = true; Enable();
                note.ForeColor = Theme.Gold;   // gold, as the main window uses
                note.Text = "This plan was answered somewhere else (by voice, or in another window), so there's nothing more to do here.";
            })); } catch { checking = false; }
        });
    }

    void Answer(string text, bool buildNow, string doing)
    {
        busy = true; Enable(); note.Text = doing;
        ThreadPool.QueueUserWorkItem(_ =>
        {
            string o;
            try { o = FirestarterApp.RunWithInput("reply " + id + (buildNow ? " --build" : "") + " -", text); }
            catch (Exception ex) { o = "can't do that: " + ex.Message; }
            try { BeginInvoke((Action)(() => {
                bool failed = o.StartsWith("can't") || o.Contains("Traceback") || o == "";
                ThemedBox.Show(this, o == "" ? "No answer came back from The Smithy." : o, FirestarterApp.Name,
                               MessageBoxButtons.OK, failed ? MessageBoxIcon.Warning : MessageBoxIcon.None);
                if (failed) { busy = false; Enable(); note.Text = ""; } else Close();
            })); } catch { }
        });
    }
}
#endif

// "Progress" window: each step of the running task as it happens (Nov 13, the user: "a running step by
// step as it progresses thru the task", to keep in a corner). Reads state\<worker>-status-steps.jsonl,
// which the worker writes (worker_engine.StepFile); Othos's Task Mode reads the same lines aloud.
// Only reads files; it starts and stops nothing.
class ProgressForm : Form
{
    static Color Bg { get { return Theme.Bg; } }
    static Color Ink { get { return Theme.Ink; } }
    static Color Dim { get { return Theme.Dim; } }
    static Color Accent { get { return Theme.Accent; } }
    static Color Gold { get { return Theme.Gold; } }
    static Color PurpleFill { get { return Theme.Fill; } }
    static Color PurpleLine { get { return Theme.Line; } }
    static Color Panel { get { return Theme.Panel; } }
    static readonly JavaScriptSerializer Json = new JavaScriptSerializer();
    static readonly string StepsFile = Path.Combine(Path.GetDirectoryName(FirestarterApp.StatusFile),
        Path.GetFileNameWithoutExtension(FirestarterApp.StatusFile) + "-steps.jsonl");

    readonly Label task = new Label();
    readonly Panel bar = new Panel();
    readonly RichTextBox lines = new RichTextBox();
    readonly CheckBox onTop = new CheckBox();
    readonly System.Windows.Forms.Timer timer = new System.Windows.Forms.Timer();
    double frac;
    long pos;
    string lastTask = "";

    public ProgressForm()
    {
        Text = FirestarterApp.Name + ": progress";
        try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }
        FormBorderStyle = FormBorderStyle.Sizable; MaximizeBox = false; MinimizeBox = true;
        BackColor = Bg; ForeColor = Ink; Font = new Font("Segoe UI", 9.5f);
        ClientSize = new Size(440, 340); MinimumSize = new Size(320, 220);
        ShowInTaskbar = false; TopMost = true;
        // the bottom-right corner of the screen, out of the way
        StartPosition = FormStartPosition.Manual;
        Rectangle wa = Screen.PrimaryScreen.WorkingArea;
        Location = new Point(wa.Right - Width - 12, wa.Bottom - Height - 12);

        var title = new Label(); title.Text = "P R O G R E S S"; title.ForeColor = Accent;
        title.Font = new Font("Segoe UI Semibold", 11f); title.SetBounds(12, 8, 300, 22);
        task.ForeColor = Ink; task.SetBounds(12, 32, 416, 20); task.AutoEllipsis = true;
        task.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
        bar.SetBounds(12, 56, 416, 8); bar.BackColor = PurpleFill;
        bar.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
        bar.Paint += (s, e) =>
        {
            int w = (int)(bar.Width * Math.Max(0, Math.Min(1, frac)));
            using (var b = new SolidBrush(Accent)) e.Graphics.FillRectangle(b, 0, 0, w, bar.Height);
        };
        lines.SetBounds(12, 72, 416, 228); lines.ReadOnly = true; lines.BorderStyle = BorderStyle.None;
        lines.BackColor = Panel; lines.ForeColor = Ink; lines.DetectUrls = false; lines.WordWrap = true;
        lines.Anchor = AnchorStyles.Top | AnchorStyles.Bottom | AnchorStyles.Left | AnchorStyles.Right;
        onTop.Text = "Keep on top"; onTop.Checked = true; onTop.ForeColor = Dim; onTop.FlatStyle = FlatStyle.Flat;
        onTop.SetBounds(12, 308, 140, 24); onTop.Anchor = AnchorStyles.Bottom | AnchorStyles.Left;
        onTop.CheckedChanged += (s, e) => TopMost = onTop.Checked;
        var close = new Button(); close.Text = "Close"; close.FlatStyle = FlatStyle.Flat;
        close.FlatAppearance.BorderColor = PurpleLine; close.FlatAppearance.MouseOverBackColor = Theme.Hover;
        close.BackColor = PurpleFill; close.ForeColor = Ink; close.SetBounds(338, 306, 90, 28);
        close.Anchor = AnchorStyles.Bottom | AnchorStyles.Right;
        close.Click += (s, e) => Close();
        CancelButton = close;
        Controls.AddRange(new Control[] { title, task, bar, lines, onTop, close });

        LoadRecent();
        timer.Interval = 1000;
        timer.Tick += (s, e) => Tick();
        timer.Start();
        Tick();
    }

    protected override void OnFormClosed(FormClosedEventArgs e) { timer.Stop(); base.OnFormClosed(e); }

    static string Get(Dictionary<string, object> s, string k)
    {
        return s != null && s.ContainsKey(k) && s[k] != null ? Convert.ToString(s[k]) : "";
    }

    static string ReadShared(string path, long from, out long end)
    {
        using (var f = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
        {
            end = f.Length;
            if (from > end) from = end;
            f.Seek(from, SeekOrigin.Begin);
            var buf = new byte[end - from];
            int n = 0;
            while (n < buf.Length) { int r = f.Read(buf, n, buf.Length - n); if (r <= 0) break; n += r; }
            int keep = Array.LastIndexOf(buf, (byte)'\n') + 1;   // whole lines only
            end = from + keep;
            return System.Text.Encoding.UTF8.GetString(buf, 0, keep);
        }
    }

    // the last 40 steps already there, so it isn't empty when opened part way through a task
    void LoadRecent()
    {
        try
        {
            string all = ReadShared(StepsFile, 0, out pos);
            string[] ls = all.Split(new[] { '\n' }, StringSplitOptions.RemoveEmptyEntries);
            for (int i = Math.Max(0, ls.Length - 40); i < ls.Length; i++) AddLine(ls[i]);
        }
        catch { AddText(DateTime.Now.ToString("HH:mm:ss"), "No steps yet. They appear here as a task runs.", Dim); }
    }

    void AddLine(string json)
    {
        Dictionary<string, object> d;
        try { d = Json.Deserialize<Dictionary<string, object>>(json); } catch { return; }
        string t = Get(d, "task"), text = Get(d, "text");
        if (t != "" && t != lastTask)
        {
            if (lastTask != "") AddText("", "", Dim);
            lastTask = t;
        }
        string when = "";
        try { when = new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc).AddSeconds(Convert.ToDouble(d["ts"])).ToLocalTime().ToString("h:mm:ss"); } catch { }
        string low = text.ToLowerInvariant();
        Color c = low.StartsWith("started task") || low.Contains(" is done") ? Accent
                : low.Contains("wait") || low.Contains("slow down") || low.Contains("couldn't") || low.Contains("failed")
                  || low.Contains("cut off") || low.Contains("left out") || low.Contains("can't") || low.Contains("cancelled") ? Gold
                : Ink;
        AddText(when, text, c);
    }

    void AddText(string when, string text, Color c)
    {
        lines.SelectionStart = lines.TextLength; lines.SelectionLength = 0;
        if (when != "") { lines.SelectionColor = Dim; lines.AppendText(when + "  "); }
        lines.SelectionColor = c; lines.AppendText(text + "\n");
        lines.SelectionStart = lines.TextLength; lines.ScrollToCaret();
    }

    void Tick()
    {
        Dictionary<string, object> s = null;
        try { s = Json.Deserialize<Dictionary<string, object>>(File.ReadAllText(FirestarterApp.StatusFile)); } catch { }
        string tid = Get(s, "task_id"), st = Get(s, "state");
        double p = 0;
        if (tid != "" && Get(s, "progress") != "") double.TryParse(Get(s, "progress"), System.Globalization.NumberStyles.Float,
                                                                    System.Globalization.CultureInfo.InvariantCulture, out p);
        frac = tid != "" ? p : 0;
        string el = Get(s, "elapsed");
        task.Text = tid != "" ? "Task " + tid + ": " + Get(s, "task_title") + "   " + (int)(p * 100) + "%" + (el != "" ? ", " + el + " s" : "")
                  : st == "" ? FirestarterApp.Name + " isn't running" : "No task running (" + st + ")";
        task.ForeColor = st == "waiting for free tokens" || st == "paused" || st == "held back" ? Gold : Ink;
        bar.Invalidate();
        try
        {
            if (new FileInfo(StepsFile).Length < pos) { lines.Clear(); lastTask = ""; pos = 0; }   // trimmed
            long end;
            string more = ReadShared(StepsFile, pos, out end);
            pos = end;
            foreach (string l in more.Split(new[] { '\n' }, StringSplitOptions.RemoveEmptyEntries)) AddLine(l);
        }
        catch { }
    }
}

#if !SMITHY
// "WordPress drafts" window: finished WordPress article tasks. Send puts the chosen one on
// the site as a DRAFT (site_wordpress.py via "worker.py wp-send"), after you confirm. Nothing
// is published; each task is sent once.
class WordPressForm : Form
{
    static Color Bg { get { return Theme.Bg; } }
    static Color Ink { get { return Theme.Ink; } }
    static Color Dim { get { return Theme.Dim; } }
    static Color Ember { get { return Theme.Accent; } }
    static Color Gold { get { return Theme.Gold; } }
    static Color PurpleFill { get { return Theme.Fill; } }
    static Color PurpleLine { get { return Theme.Line; } }

    readonly ListBox list = new ListBox();
    readonly Label detail = new Label(), result = new Label();
    readonly Button send = new Button(), close = new Button();
    readonly List<Dictionary<string, object>> items = new List<Dictionary<string, object>>();

    public WordPressForm()
    {
        Text = "Firestarter: WordPress drafts";
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false; MinimizeBox = false;
        StartPosition = FormStartPosition.CenterParent;
        ClientSize = new Size(560, 420);
        AutoAnchor.Fit(this, true);
        BackColor = Bg; ForeColor = Ink;
        Font = new Font("Segoe UI", 10f);

        var head = new Label();
        head.Text = "Finished WordPress articles. Send puts one on your site as a draft: never published.";
        head.ForeColor = Dim; head.SetBounds(16, 12, 528, 40);
        Controls.Add(head);

        list.SetBounds(16, 56, 528, 160);
        list.BackColor = PurpleFill; list.ForeColor = Ink; list.BorderStyle = BorderStyle.FixedSingle;
        list.SelectedIndexChanged += (s, e) => ShowDetail();
        Controls.Add(list);

        detail.SetBounds(16, 224, 528, 96); detail.ForeColor = Ink;
        Controls.Add(detail);
        result.SetBounds(16, 322, 528, 48); result.ForeColor = Gold;
        Controls.Add(result);

        Style(send, "Send as WordPress draft", 16, 376, 250);
        send.Enabled = false;
        send.Click += (s, e) => Send();
        Style(close, "Close", 444, 376, 100);
        close.Click += (s, e) => Close();
        LoadList();
    }

    void Style(Button b, string text, int x, int y, int w)
    {
        b.Text = text; b.SetBounds(x, y, w, 32);
        b.FlatStyle = FlatStyle.Flat;
        b.FlatAppearance.BorderColor = PurpleLine;
        b.BackColor = PurpleFill; b.ForeColor = Ink;
        Controls.Add(b);
    }

    static string Get(Dictionary<string, object> s, string k)
    {
        return s != null && s.ContainsKey(k) && s[k] != null ? Convert.ToString(s[k]) : "";
    }

    void LoadList()
    {
        list.Items.Clear(); items.Clear();
        list.Items.Add("Loading…");
        ThreadPool.QueueUserWorkItem(_ =>
        {
            System.Collections.ArrayList got = null;
            try { got = new JavaScriptSerializer().Deserialize<System.Collections.ArrayList>(FirestarterApp.Run("wp-list")); } catch { }
            try { BeginInvoke((Action)(() => Fill(got))); } catch { }
        });
    }

    void Fill(System.Collections.ArrayList got)
    {
        list.Items.Clear(); items.Clear();
        if (got != null)
            foreach (var o in got)
            {
                var d = o as Dictionary<string, object>;
                if (d == null) continue;
                items.Add(d);
                list.Items.Add("Task " + Get(d, "id") + " (" + Get(d, "kind") + "): " + Get(d, "title") +
                               (Get(d, "sent") != "" ? "   [sent]" : ""));
            }
        if (items.Count == 0)
            list.Items.Add(got == null ? "Couldn't read the task list" : "No finished WordPress articles yet.");
        else list.SelectedIndex = 0;
        ShowDetail();
        if (items.Count == 0)
            detail.Text = got == null ? "Try  worker.py wp-list  in PowerShell to see why."
                                      : "Choose WordPress in the Site row, then ask Firestarter for an article.";
    }

    Dictionary<string, object> Current()
    {
        int i = list.SelectedIndex;
        return i >= 0 && i < items.Count ? items[i] : null;
    }

    void ShowDetail()
    {
        var d = Current();
        if (d == null) { detail.Text = ""; send.Enabled = false; return; }
        bool ready = Get(d, "ready") == "True";
        string sent = Get(d, "sent");
        detail.Text = Get(d, "title") + "\n\n" + Get(d, "excerpt") +
                      (sent != "" ? "\n\nAlready " + sent + "." : !ready ? "\n\nThis result has no title or body to send." : "");
        send.Enabled = ready && sent == "";
    }

    void Send()
    {
        var d = Current();
        if (d == null) return;
        string id = Get(d, "id");
        var ok = ThemedBox.Show(this, "Send Firestarter task " + id + ", \"" + Get(d, "title") + "\", to your WordPress site as a " +
                                 Get(d, "kind") + " DRAFT?\n\nIt won't be published. You can edit or delete it in WordPress.",
                                 "Send as WordPress draft", MessageBoxButtons.YesNo, MessageBoxIcon.Question, MessageBoxDefaultButton.Button2);
        if (ok != DialogResult.Yes) return;
        send.Enabled = false;
        result.ForeColor = Gold;
        result.Text = "Sending…";
        ThreadPool.QueueUserWorkItem(_ =>
        {
            string o = "";
            try { o = FirestarterApp.Run("wp-send " + id).Trim(); } catch (Exception ex) { o = "Not sent: " + ex.Message; }
            if (o == "") o = "Not sent: something went wrong (try worker.py wp-send " + id + " in PowerShell to see why)";
            try { BeginInvoke((Action)(() => {
                result.ForeColor = o.StartsWith("Sent") ? Ember : Gold;
                result.Text = o;
                LoadList();
            })); } catch { }
        });
    }
}
#endif

#if !SMITHY
// "Passwords and keys" window: Firestarter's own vault (site_vault.py, "worker.py vault-..."): the hosting token,
// SFTP/FTPS login, SSH key, site tokens and download keys it needs. Kept protected by Windows on this PC only; the
// list shows the last 4 characters at most. A secret goes to the worker on stdin, never on a command line. Copy puts
// one on the clipboard (kept out of clipboard history and cloud sync) and clears it after 30 seconds; Copy and
// Remove each ask first, with No as the default.
// The Secret box. A one-line masked box keeps only the first line of a paste, so a paste is offered whole to Whole first
// (true: taken, nothing goes into the box). Clip is where a paste reads from (a test gives its own text).
class SecretBox : TextBox
{
    public Func<string> Clip = () => Clipboard.GetText();
    public Func<string, bool> Whole;

    protected override void WndProc(ref Message m)
    {
        if (m.Msg == 0x302 && Whole != null)        // WM_PASTE: Ctrl+V, Shift+Insert and the right-click menu
        {
            string t = "";
            try { t = Clip(); } catch { }
            if (Whole(t)) return;
        }
        base.WndProc(ref m);
    }
}

class VaultForm : Form
{
    static Color Bg { get { return Theme.Bg; } }
    static Color Ink { get { return Theme.Ink; } }
    static Color Dim { get { return Theme.Dim; } }
    static Color Ember { get { return Theme.Accent; } }
    static Color Gold { get { return Theme.Gold; } }
    static Color PurpleFill { get { return Theme.Fill; } }
    static Color PurpleLine { get { return Theme.Line; } }
    static Color NameWrong { get { return Theme.NameWrong; } }         // the Name box when its name can't be used (dark gold)
    // kept the same as site_vault.py's _NAME and NAME_RULE (tests\test_site_vault.py compares them)
    const string NameRule = @"^[A-Za-z0-9][A-Za-z0-9 ._@+-]{0,253}\z";
    const string NameRuleText = "Name: up to 254 letters, digits, spaces or . _ - @ +, starting with a letter or " +
                                "digit (an email is fine).";

    readonly ListBox list = new ListBox();
    readonly TextBox name = new TextBox();
    readonly SecretBox secret = new SecretBox();
    string pasted;                                      // a paste of several lines (an SSH key), kept here so it stays hidden
    readonly ComboBox kind = new ComboBox();
    readonly Label result = new Label();
    readonly Button save = new Button(), fromFile = new Button(), copy = new Button(), remove = new Button(), close = new Button();
    readonly List<Dictionary<string, object>> items = new List<Dictionary<string, object>>();
    readonly List<string> kinds = new List<string>();
    readonly bool offline;                              // a test's window: asks the worker nothing
    string keyFile = "";                                // an SSH key chosen with "From file...", sent on Save
    System.Windows.Forms.Timer clearTimer;
    string onClipboard;                                 // what Copy put there, until it is cleared

    public VaultForm() : this(null, null) { }

    // offline: the list and kinds a test gives, so nothing runs the worker
    public VaultForm(List<Dictionary<string, object>> fakeList, Dictionary<string, object> fakeKinds)
    {
        offline = fakeList != null;
        Text = "Firestarter: passwords and keys";
        try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false; MinimizeBox = false;
        StartPosition = FormStartPosition.CenterParent;
        BackColor = Bg; ForeColor = Ink;
        Font = new Font("Segoe UI", 10f);

        var head = new Label();
        head.Text = "Firestarter's own passwords and keys (hosting, SFTP, site tokens), protected by Windows on this PC. " +
                    "Only the last 4 characters are shown. Not for your personal passwords.";
        // as tall as its text needs in the window's font (Dec 10 2026: a fixed 44 cut the third line off); the rest moves down
        int dy = Math.Max(0, TextRenderer.MeasureText(head.Text, Font, new Size(528, 0), TextFormatFlags.WordBreak).Height + 4 - 44);
        head.ForeColor = Dim; head.SetBounds(16, 12, 528, 44 + dy);
        Controls.Add(head);
        ClientSize = new Size(560, 470 + dy);
        AutoAnchor.Fit(this, true);

        list.SetBounds(16, 60 + dy, 528, 150);
        list.BackColor = PurpleFill; list.ForeColor = Ink; list.BorderStyle = BorderStyle.FixedSingle;
        list.SelectedIndexChanged += (s, e) => { bool on = Picked() != null; SetOn(copy, on); SetOn(remove, on); };
        Controls.Add(list);

        Style(copy, "Copy\u2026", 16, 218 + dy, 120);
        SetOn(copy, false); copy.Click += (s, e) => { if (On(copy)) Copy(); };
        Style(remove, "Remove\u2026", 146, 218 + dy, 120);
        SetOn(remove, false); remove.Click += (s, e) => { if (On(remove)) Remove(); };

        AddLabel("Name", 16, 268 + dy);
        name.SetBounds(130, 264 + dy, 414, 26); name.MaxLength = 254;   // an email address can be this long
        name.BackColor = PurpleFill; name.ForeColor = Ink; name.BorderStyle = BorderStyle.FixedSingle;
        Controls.Add(name);
        AddLabel("Kind", 16, 302 + dy);
        kind.SetBounds(130, 298 + dy, 414, 26); kind.DropDownStyle = ComboBoxStyle.DropDownList;
        kind.BackColor = PurpleFill; kind.ForeColor = Ink; kind.FlatStyle = FlatStyle.Flat;
        kind.SelectedIndexChanged += (s, e) => KindChanged();
        Controls.Add(kind);
        AddLabel("Secret", 16, 336 + dy);
        secret.SetBounds(130, 332 + dy, 300, 26); secret.UseSystemPasswordChar = true;
        secret.BackColor = PurpleFill; secret.ForeColor = Ink; secret.BorderStyle = BorderStyle.FixedSingle;
        secret.Whole = Paste;
        secret.TextChanged += (s, e) => { if (secret.Text != "") pasted = null; };      // typing replaces the paste
        Controls.Add(secret);
        Style(fromFile, "From file\u2026", 440, 330 + dy, 104);
        SetOn(fromFile, false); fromFile.Click += (s, e) => { if (On(fromFile)) PickKeyFile(); };

        result.SetBounds(16, 368 + dy, 528, 44); result.ForeColor = Gold;
        Controls.Add(result);
        Style(save, "Save", 16, 420 + dy, 120);
        save.Click += (s, e) => Save();
        Style(close, "Close", 444, 420 + dy, 100);
        close.Click += (s, e) => Close();
        FormClosed += (s, e) => { if (clearTimer != null) clearTimer.Dispose(); ClearClipboard(); };   // closing early still clears it

        if (offline) { FillKinds(fakeKinds); Fill(fakeList); }
        else { LoadKinds(); LoadList(); }
    }

    // a button that can't be used yet stays enabled (Windows would draw its text greyed out, unreadable on the dark
    // background: Dec 10 2026) but dim, and its click does nothing until it can be used
    void SetOn(Button b, bool on) { b.Tag = on; b.ForeColor = on ? Ink : Dim; }
    static bool On(Button b) { return b.Tag is bool && (bool)b.Tag; }

    void AddLabel(string text, int x, int y)
    {
        var l = new Label(); l.Text = text; l.ForeColor = Dim; l.SetBounds(x, y, 110, 22);
        Controls.Add(l);
    }

    void Style(Button b, string text, int x, int y, int w)
    {
        b.Text = text; b.SetBounds(x, y, w, 32);
        b.FlatStyle = FlatStyle.Flat;
        b.FlatAppearance.BorderColor = PurpleLine;
        b.BackColor = PurpleFill; b.ForeColor = Ink;
        Controls.Add(b);
    }

    static string Get(Dictionary<string, object> s, string k)
    {
        return s != null && s.ContainsKey(k) && s[k] != null ? Convert.ToString(s[k]) : "";
    }

    // a name goes on the command line in quotes (names are letters, digits, spaces, dots, dashes, underscores only)
    static string Q(string s) { return "\"" + s.Replace("\"", "") + "\""; }

    Dictionary<string, object> Picked()
    {
        int i = list.SelectedIndex;
        return i >= 0 && i < items.Count ? items[i] : null;
    }

    void LoadKinds()
    {
        ThreadPool.QueueUserWorkItem(_ =>
        {
            Dictionary<string, object> got = null;
            try { got = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(FirestarterApp.Run("vault-kinds")); } catch { }
            try { BeginInvoke((Action)(() => FillKinds(got))); } catch { }
        });
    }

    void FillKinds(Dictionary<string, object> got)
    {
        kind.Items.Clear(); kinds.Clear();
        if (got != null) foreach (var k in got) { kinds.Add(k.Key); kind.Items.Add(Convert.ToString(k.Value)); }
        if (kind.Items.Count > 0) kind.SelectedIndex = 0;
        else result.Text = "Couldn't read the kinds from the worker.";
    }

    void KindChanged()
    {
        bool key = kind.SelectedIndex >= 0 && kinds[kind.SelectedIndex] == "ssh-key";
        SetOn(fromFile, key);
        if (!ManyLines) pasted = null;
        if (!key) keyFile = "";
        secret.Enabled = !key || keyFile == "";
    }

    void LoadList()
    {
        list.Items.Clear(); items.Clear();
        list.Items.Add("Loading…");
        ThreadPool.QueueUserWorkItem(_ =>
        {
            List<Dictionary<string, object>> got = null;
            try
            {
                var raw = new JavaScriptSerializer().Deserialize<System.Collections.ArrayList>(FirestarterApp.Run("vault-list"));
                got = new List<Dictionary<string, object>>();
                foreach (var o in raw) got.Add((Dictionary<string, object>)o);
            }
            catch { }
            try { BeginInvoke((Action)(() => Fill(got))); } catch { }
        });
    }

    void Fill(List<Dictionary<string, object>> got)
    {
        list.Items.Clear(); items.Clear();
        if (got == null) { list.Items.Add("Couldn't read the vault."); return; }
        foreach (var d in got)
        {
            items.Add(d);
            list.Items.Add(Get(d, "name") + "   (" + Get(d, "label") + ")   " + Get(d, "shown") +
                           (Get(d, "saved") != "" ? "   saved " + Get(d, "saved") : ""));
        }
        if (items.Count == 0) list.Items.Add("Nothing saved yet.");
        SetOn(copy, false); SetOn(remove, false);
    }

    // the kinds site_vault.py keeps with their line breaks (MULTI_LINE)
    bool ManyLines { get { return kind.SelectedIndex >= 0 && (kinds[kind.SelectedIndex] == "ssh-key" || kinds[kind.SelectedIndex] == "other"); } }

    bool Paste(string text)
    {
        if (text.TrimEnd('\r', '\n').IndexOfAny(new[] { '\r', '\n' }) < 0) return false;   // one line: an ordinary paste
        result.ForeColor = Gold;
        if (!ManyLines) { result.Text = "This kind is one line; paste it without line breaks."; return true; }
        secret.Text = "";
        pasted = text.Replace("\r\n", "\n").Replace('\r', '\n');
        result.ForeColor = Ink;
        result.Text = "Pasted " + pasted.TrimEnd('\n').Split('\n').Length + " lines, kept hidden. Save keeps them all.";
        return true;
    }

    // what Save sends
    string Value() { return keyFile != "" ? File.ReadAllText(keyFile) : pasted ?? secret.Text; }

    void PickKeyFile()
    {
        using (var d = new OpenFileDialog())
        {
            d.Title = "Choose the SSH private key file";
            d.Filter = "All files (*.*)|*.*";
            if (d.ShowDialog(this) != DialogResult.OK) return;
            var info = new FileInfo(d.FileName);
            if (info.Length > 20000) { result.ForeColor = Gold; result.Text = "That file is too big to be an SSH key."; return; }
            keyFile = d.FileName;
            secret.Text = ""; pasted = null; secret.Enabled = false;
            result.ForeColor = Ink; result.Text = "Key file chosen: " + info.Name + ". Save keeps a protected copy.";
        }
    }

    void Save()
    {
        string n = name.Text.Trim();
        name.BackColor = PurpleFill;
        if (n == "" || kind.SelectedIndex < 0) { result.ForeColor = Gold; result.Text = "Give it a name and a kind."; return; }
        // the same rule as site_vault.py's names, checked here so a name it would refuse doesn't clear the secret box
        if (!System.Text.RegularExpressions.Regex.IsMatch(n, NameRule))
        {
            name.BackColor = NameWrong; name.Focus();
            result.ForeColor = Gold; result.Text = NameRuleText; return;
        }
        string value;
        try { value = Value(); }
        catch (Exception ex) { result.ForeColor = Gold; result.Text = "Couldn't read the key file: " + ex.Message; return; }
        if (value == "") { result.ForeColor = Gold; result.Text = "The secret is empty."; return; }
        string k = kinds[kind.SelectedIndex];
        foreach (var d in items)
            if (Get(d, "name") == n && ThemedBox.Show(this, "\"" + n + "\" is already saved. Replace it?", "Firestarter: passwords and keys",
                    MessageBoxButtons.YesNo, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) != DialogResult.Yes) return;
        save.Enabled = false;
        secret.Text = ""; pasted = null;
        ThreadPool.QueueUserWorkItem(_ =>
        {
            string o;
            // as base64 of its UTF-8 bytes: .NET Framework can't set stdin to UTF-8, so other characters would change on the way
            try { o = FirestarterApp.RunWithInput("vault-add " + Q(n) + " " + k + " --b64",
                                                  Convert.ToBase64String(System.Text.Encoding.UTF8.GetBytes(value))); }
            catch (Exception ex) { o = "Not saved: " + ex.Message; }
            value = null;
            try { BeginInvoke((Action)(() => {
                save.Enabled = true;
                result.ForeColor = o.StartsWith("saved") ? Ember : Gold;
                result.Text = o.StartsWith("saved") ? "Saved \"" + n + "\"." : o;
                if (o.StartsWith("saved")) { name.Text = ""; keyFile = ""; KindChanged(); }
                LoadList();
            })); } catch { }
        });
    }

    void Remove()
    {
        var d = Picked();
        if (d == null) return;
        string n = Get(d, "name");
        if (ThemedBox.Show(this, "Remove \"" + n + "\" from Firestarter's vault?\n\nThis can't be undone here.", "Firestarter: passwords and keys",
                MessageBoxButtons.YesNo, MessageBoxIcon.Warning, MessageBoxDefaultButton.Button2) != DialogResult.Yes) return;
        ThreadPool.QueueUserWorkItem(_ =>
        {
            string o = "";
            try { o = FirestarterApp.Run("vault-remove " + Q(n)).Trim(); } catch (Exception ex) { o = ex.Message; }
            try { BeginInvoke((Action)(() => { result.ForeColor = o == "removed" ? Ember : Gold;
                result.Text = o == "removed" ? "Removed \"" + n + "\"." : o; LoadList(); })); } catch { }
        });
    }

    void Copy()
    {
        var d = Picked();
        if (d == null) return;
        string n = Get(d, "name");
        if (ThemedBox.Show(this, "Copy \"" + n + "\" to the clipboard?\n\nIt is cleared after 30 seconds and kept out of clipboard history.",
                "Firestarter: passwords and keys", MessageBoxButtons.YesNo, MessageBoxIcon.Question, MessageBoxDefaultButton.Button2) != DialogResult.Yes) return;
        ThreadPool.QueueUserWorkItem(_ =>
        {
            string o = "";
            try { o = FirestarterApp.Run("vault-reveal " + Q(n)); } catch { }
            if (o.EndsWith("\r\n")) o = o.Substring(0, o.Length - 2); else if (o.EndsWith("\n")) o = o.Substring(0, o.Length - 1);
            try { BeginInvoke((Action)(() => PutOnClipboard(n, o))); } catch { }
        });
    }

    void PutOnClipboard(string n, string value)
    {
        if (value == "" || value.StartsWith("no such name")) { result.ForeColor = Gold; result.Text = "Couldn't read \"" + n + "\"."; return; }
        var data = new DataObject();
        data.SetData(DataFormats.UnicodeText, value);
        // kept out of Windows' clipboard history and cloud clipboard (the formats Windows reads for that)
        data.SetData("ExcludeClipboardContentFromMonitorProcessing", new MemoryStream(new byte[] { 0, 0, 0, 0 }));
        data.SetData("CanIncludeInClipboardHistory", new MemoryStream(new byte[] { 0, 0, 0, 0 }));
        data.SetData("CanUploadToCloudClipboard", new MemoryStream(new byte[] { 0, 0, 0, 0 }));
        try { Clipboard.SetDataObject(data, false); }
        catch { result.ForeColor = Gold; result.Text = "The clipboard is busy; try again."; return; }
        result.ForeColor = Ember; result.Text = "\"" + n + "\" is on the clipboard for 30 seconds.";
        if (clearTimer != null) clearTimer.Dispose();
        clearTimer = new System.Windows.Forms.Timer();
        clearTimer.Interval = 30000;
        onClipboard = value;
        clearTimer.Tick += (s, e) => { clearTimer.Stop(); ClearClipboard(); if (!IsDisposed) result.Text = "Clipboard cleared."; };
        clearTimer.Start();
    }

    // clears the clipboard only if it still holds what Copy put there (something copied since is left alone)
    void ClearClipboard()
    {
        if (onClipboard == null) return;
        try { if (Clipboard.ContainsText() && Clipboard.GetText() == onClipboard) Clipboard.Clear(); } catch { }
        onClipboard = null;
    }
}

// "Hosting" window, SFTP or FTPS (site_sftp.py, "worker.py sftp-..."): the connection settings (no secrets: the SSH key and
// its passphrase, or the password, are picked by their names in Passwords and keys; "Connect by" chooses SFTP or FTPS,
// "Log in with" key or password for SFTP; FTPS takes a password only),
// Check connection, and a folder list that only looks. The
// first check shows the server's fingerprint; Trust saves it only after the user's yes (No is the default). A server
// whose key changed is refused until the user trusts the new key. Nothing here uploads, changes or deletes anything.
class SftpForm : Form
{
    static Color Bg { get { return Theme.Bg; } }
    static Color Ink { get { return Theme.Ink; } }
    static Color Dim { get { return Theme.Dim; } }
    static Color Ember { get { return Theme.Accent; } }
    static Color Gold { get { return Theme.Gold; } }
    static Color PurpleFill { get { return Theme.Fill; } }
    static Color PurpleLine { get { return Theme.Line; } }
    const string NoPassphrase = "(none)";

    readonly TextBox host = new TextBox(), port = new TextBox(), user = new TextBox(), folder = new TextBox();
    readonly ComboBox protocol = new ComboBox(), key = new ComboBox(), pass = new ComboBox(), password = new ComboBox();
    readonly Label passwordOnly = new Label();
    List<Dictionary<string, object>> entries;            // Passwords and keys, names and kinds only
    bool Ftps { get { return protocol.SelectedIndex == 1; } }
    readonly RadioButton useKey = new RadioButton(), usePassword = new RadioButton();
    readonly ListBox list = new ListBox();
    readonly Label result = new Label();
    readonly Button save = new Button(), check = new Button(), trust = new Button(), close = new Button(), servers = new Button();
    Dictionary<string, object> trusted;                 // server -> fingerprint, for "Trusted servers"
    Func<Dictionary<string, object>> readShow;          // "sftp-show", read again at each "Trusted servers" press
    bool reading;                                       // that read is under way
    readonly bool offline;                              // a test's window: asks the worker nothing
    string seen = "";                                   // the fingerprint the last check showed, for Trust
    bool changedKey;                                    // that server showed a key other than the approved one

    public SftpForm() : this(null, null) { }

    public SftpForm(Dictionary<string, object> fakeShow, List<Dictionary<string, object>> fakeVault)
    {
        offline = fakeShow != null;
        readShow = () => offline ? fakeShow : Json(FirestarterApp.Run("sftp-show"));
        Text = "Firestarter: hosting";
        try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false; MinimizeBox = false;
        StartPosition = FormStartPosition.CenterParent;
        BackColor = Bg; ForeColor = Ink;
        Font = new Font("Segoe UI", 10f);

        var head = new Label();
        head.Text = "Firestarter's connection to your hosting, by SFTP or FTPS (encrypted FTP). For now it only looks: it " +
                    "lists folders and changes nothing. Keys and passwords are picked from Passwords and keys.";
        int hh = TextRenderer.MeasureText(head.Text, Font, new Size(528, 0), TextFormatFlags.WordBreak).Height + 4;
        head.ForeColor = Dim; head.SetBounds(16, 12, 528, hh);
        Controls.Add(head);

        int y = head.Bottom + 10;
        Pick("Connect by", protocol, y); y += 34;
        protocol.Items.Add("SFTP (usually port 22)"); protocol.Items.Add("FTPS, encrypted FTP (usually port 21)");
        protocol.SelectedIndex = 0;
        Field("Host", host, y, 414, 253); y += 34;
        Field("Port", port, y, 80, 5); y += 34;
        Field("User", user, y, 414, 254); y += 34;
        AddLabel("Log in with", y);
        Radio(useKey, "SSH key", 130, y); Radio(usePassword, "Password", 250, y);
        useKey.Checked = true;
        useKey.CheckedChanged += (s, e) => AuthChanged();
        passwordOnly.Text = "Password (FTPS has no SSH keys)"; passwordOnly.ForeColor = Dim; passwordOnly.SetBounds(130, y + 4, 414, 22);
        passwordOnly.Visible = false;
        Controls.Add(passwordOnly);
        y += 34;
        Pick("SSH key", key, y); y += 34;
        Pick("Passphrase", pass, y); y += 34;
        Pick("Password", password, y); y += 34;
        AuthChanged();
        protocol.SelectedIndexChanged += (s, e) => ProtocolChanged();
        Field("Start folder", folder, y, 414, 500); y += 36;
        // FTPS: the widest start folder is public_html (Dec 14, the user): Firestarter may use all of it, but must not reach the
        // folders above it (the account root)
        var ftpsNote = new Label(); ftpsNote.Name = "ftpsNote"; ftpsNote.ForeColor = Gold;
        ftpsNote.Text = "For FTPS, save the login with its start folder set to public_html (or the site's own web folder), " +
                        "never the account root. Firestarter may use everything inside public_html, but then cannot reach " +
                        "the folders above it.";
        int nh = TextRenderer.MeasureText(ftpsNote.Text, Font, new Size(528, 0), TextFormatFlags.WordBreak).Height + 4;
        ftpsNote.SetBounds(16, y, 528, nh); Controls.Add(ftpsNote); y += nh + 8;

        Style(save, "Save", 16, y, 64);
        save.Click += (s, e) => Run(false);
        Style(check, "Check connection", 86, y, 136);
        check.Click += (s, e) => Run(true);
        Style(trust, "Trust this server…", 228, y, 144);
        SetOn(trust, false); trust.Click += (s, e) => { if (On(trust)) Trust(); };
        Style(servers, "Trusted servers…", 378, y, 166);
        servers.Click += (s, e) => OpenTrusted();
        y += 42;
        result.SetBounds(16, y, 528, 88); result.ForeColor = Ink;
        Controls.Add(result);
        y += 92;
        list.SetBounds(16, y, 528, 140);
        list.BackColor = PurpleFill; list.ForeColor = Ink; list.BorderStyle = BorderStyle.FixedSingle;
        Controls.Add(list);
        y += 148;
        Style(close, "Close", 444, y, 100);
        close.Click += (s, e) => Close();
        CancelButton = close;                           // Escape closes, changing nothing
        ClientSize = new Size(560, y + 32 + 14);
        // on a screen too short for it, the window scrolls: the content keeps its full size
        Size full = ClientSize;
        servers.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;     // stays beside Trust (set once the width is)
        AutoScroll = true; AutoScrollMinSize = full;
        AutoAnchor.Fit(this, true);
        Load += (s, e) => KeepOnScreen(full);

        if (offline) Fill(fakeShow, fakeVault);
        else Load += (s, e) => LoadAll();
    }

    void SetOn(Button b, bool on) { b.Tag = on; b.ForeColor = on ? Ink : Dim; }
    static bool On(Button b) { return b.Tag is bool && (bool)b.Tag; }

    void AddLabel(string text, int y)
    {
        var l = new Label(); l.Text = text; l.ForeColor = Dim; l.SetBounds(16, y + 4, 110, 22);
        Controls.Add(l);
    }

    void Field(string label, TextBox t, int y, int w, int max)
    {
        AddLabel(label, y);
        t.SetBounds(130, y, w, 26); t.MaxLength = max;
        t.BackColor = PurpleFill; t.ForeColor = Ink; t.BorderStyle = BorderStyle.FixedSingle;
        Controls.Add(t);
    }

    void Pick(string label, ComboBox c, int y)
    {
        AddLabel(label, y);
        c.SetBounds(130, y, 414, 26); c.DropDownStyle = ComboBoxStyle.DropDownList;
        c.BackColor = PurpleFill; c.ForeColor = Ink; c.FlatStyle = FlatStyle.Flat;
        Controls.Add(c);
    }

    void Style(Button b, string text, int x, int y, int w)
    {
        b.Text = text; b.SetBounds(x, y, w, 32);
        b.FlatStyle = FlatStyle.Flat;
        b.FlatAppearance.BorderColor = PurpleLine;
        b.BackColor = PurpleFill; b.ForeColor = Ink;
        Controls.Add(b);
    }

    void Radio(RadioButton r, string text, int x, int y)
    {
        r.Text = text; r.SetBounds(x, y + 2, 110, 24); r.ForeColor = Ink; r.FlatStyle = FlatStyle.Flat;
        Controls.Add(r);
    }

    // key or password: only the boxes for the chosen way can be used (FTPS: a password only, so no choice is shown)
    void AuthChanged()
    {
        bool keyed = !Ftps && useKey.Checked;
        useKey.Visible = usePassword.Visible = !Ftps; passwordOnly.Visible = Ftps;
        key.Enabled = pass.Enabled = keyed;
        password.Enabled = !keyed;
    }

    // the usual port follows the choice (another number is left alone), and so do the passwords offered
    void ProtocolChanged()
    {
        if (port.Text.Trim() == (Ftps ? "22" : "21")) port.Text = Ftps ? "21" : "22";
        FillPasswords(Convert.ToString(password.SelectedItem));
        AuthChanged();
    }

    void FillPasswords(string chosen)
    {
        password.Items.Clear();
        if (entries != null)
            foreach (var d in entries)
                if (Get(d, "kind") == (Ftps ? "ftps-password" : "sftp-password")) password.Items.Add(Get(d, "name"));
        password.SelectedIndex = password.Items.Count == 0 ? -1 : Math.Max(0, password.Items.IndexOf(chosen));
    }

    static string Get(Dictionary<string, object> s, string k)
    {
        return s != null && s.ContainsKey(k) && s[k] != null ? Convert.ToString(s[k]) : "";
    }

    // one argument on the worker's command line: no quotes inside, no backslash before the closing quote
    static string Q(string s) { return "\"" + s.Replace("\"", "").TrimEnd('\\') + "\""; }

    // the sftp-set command for what the boxes say, or null (and why) when the chosen way has nothing picked
    string SetArgs(out string why)
    {
        why = null;
        string args = "sftp-set " + Q(host.Text.Trim()) + " " + Q(port.Text.Trim()) + " " + Q(user.Text.Trim()) + " " + Q(folder.Text.Trim());
        if (!Ftps && useKey.Checked)
        {
            if (key.SelectedIndex < 0) { why = "Pick the SSH key (save it in Passwords and keys first, kind \"SSH private key\")."; return null; }
            string pp = pass.SelectedIndex > 0 ? Convert.ToString(pass.SelectedItem) : "";
            return args + " --key " + Q(Convert.ToString(key.SelectedItem)) + (pp != "" ? " --passphrase " + Q(pp) : "");
        }
        if (password.SelectedIndex < 0) { why = "Pick the password (save it in Passwords and keys first, kind \"" + (Ftps ? "FTPS" : "SFTP") + " password\")."; return null; }
        return args + " --password " + Q(Convert.ToString(password.SelectedItem)) + (Ftps ? " --ftps" : "");
    }

    static Dictionary<string, object> Json(string text)
    {
        try { return new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(text); } catch { return null; }
    }

    void Say(string text, Color c) { result.ForeColor = c; result.Text = text; }

    void LoadAll()
    {
        Say("Loading…", Dim);
        ThreadPool.QueueUserWorkItem(_ =>
        {
            Dictionary<string, object> show = null; List<Dictionary<string, object>> vault = null;
            try
            {
                show = Json(FirestarterApp.Run("sftp-show"));
                var raw = new JavaScriptSerializer().Deserialize<System.Collections.ArrayList>(FirestarterApp.Run("vault-list"));
                vault = new List<Dictionary<string, object>>();
                foreach (var o in raw) vault.Add((Dictionary<string, object>)o);
            }
            catch { }
            try { BeginInvoke((Action)(() => Fill(show, vault))); } catch { }
        });
    }

    void Fill(Dictionary<string, object> show, List<Dictionary<string, object>> vault)
    {
        var s = show != null && show.ContainsKey("settings") ? show["settings"] as Dictionary<string, object> : null;
        entries = vault;
        TakeTrusted(show);
        protocol.SelectedIndex = Get(s, "protocol") == "ftps" ? 1 : 0;      // before the port, which it may move
        host.Text = Get(s, "host"); port.Text = Get(s, "port") != "" ? Get(s, "port") : "22";
        user.Text = Get(s, "user"); folder.Text = Get(s, "folder");
        key.Items.Clear(); pass.Items.Clear(); pass.Items.Add(NoPassphrase);
        if (vault != null)
            foreach (var d in vault)
            {
                if (Get(d, "kind") == "ssh-key") key.Items.Add(Get(d, "name"));
                if (Get(d, "kind") == "ssh-key-passphrase") pass.Items.Add(Get(d, "name"));
            }
        key.SelectedIndex = key.Items.Count == 0 ? -1 : Math.Max(0, key.Items.IndexOf(Get(s, "key")));
        pass.SelectedIndex = Math.Max(0, pass.Items.IndexOf(Get(s, "passphrase")));
        FillPasswords(Get(s, "password"));
        bool pw = Get(s, "auth") == "password" || (Get(s, "auth") == "" && key.Items.Count == 0 && password.Items.Count > 0);
        usePassword.Checked = pw; useKey.Checked = !pw; AuthChanged();
        if (vault == null) Say("Couldn't read the settings or Passwords and keys.", Gold);
        else if (Ftps && password.Items.Count == 0)
            Say("No FTPS password in Passwords and keys yet: save one there first.", Gold);
        else if (!Ftps && key.Items.Count == 0 && password.Items.Count == 0)
            Say("No SSH key or SFTP password in Passwords and keys yet: save one there first.", Gold);
        else if (Get(show, "approved") != "") Say("Approved server: " + Get(show, "approved"), Dim);
        else Say("Fill these in, then Check connection.", Dim);
    }

    // after the window is fitted to the screen: room for the scroll bar, and all of it inside the free area
    void KeepOnScreen(Size full)
    {
        if (ClientSize.Height < full.Height) Width += SystemInformation.VerticalScrollBarWidth;
        Rectangle wa = Screen.FromControl(this).WorkingArea;
        Location = new Point(Math.Max(wa.Left, Math.Min(Left, wa.Right - Width)), Math.Max(wa.Top, Math.Min(Top, wa.Bottom - Height)));
    }

    // the trusted list from an "sftp-show" answer, and its count on the button; false: the answer had no list
    bool TakeTrusted(Dictionary<string, object> show)
    {
        var t = show != null && show.ContainsKey("trusted") ? show["trusted"] as Dictionary<string, object> : null;
        if (t != null) trusted = t;
        ShowCount();
        return t != null;
    }

    void ShowCount() { servers.Text = trusted == null ? "Trusted servers…" : "Trusted servers (" + trusted.Count + ")…"; }

    // read the list now (the window may still be loading), then open it
    void OpenTrusted()
    {
        if (reading) return;
        reading = true; servers.Text = "Loading…";
        ThreadPool.QueueUserWorkItem(_ =>
        {
            Dictionary<string, object> show = null;
            try { show = readShow(); } catch { }
            try { BeginInvoke((Action)(() => {
                reading = false;
                if (!TakeTrusted(show)) { Say("Couldn't read the trusted servers.", Gold); return; }
                using (var d = new TrustedForm(trusted, offline)) { d.ShowDialog(this); trusted = d.Trusted; }
                ShowCount();
            })); } catch { }
        });
    }

    // Save the settings; with check, connect too (and list the start folder if the server is approved)
    void Run(bool connect)
    {
        string why, args = SetArgs(out why);
        if (args == null) { Say(why, Gold); return; }
        save.Enabled = check.Enabled = false; SetOn(trust, false); list.Items.Clear();
        Say(connect ? "Connecting…" : "Saving…", Dim);
        ThreadPool.QueueUserWorkItem(_ =>
        {
            var saved = offline ? null : Json(FirestarterApp.Run(args));
            Dictionary<string, object> got = null;
            if (saved != null && saved.ContainsKey("saved") && connect) got = Json(FirestarterApp.Run("sftp-check"));
            try { BeginInvoke((Action)(() => {
                save.Enabled = check.Enabled = true;
                if (saved == null || !saved.ContainsKey("saved")) Say("Not saved: " + (saved != null ? Get(saved, "error") : "the worker didn't answer"), Gold);
                else if (!connect) Say("Saved.", Ember);
                else ShowCheck(got);
            })); } catch { }
        });
    }

    void ShowCheck(Dictionary<string, object> d)
    {
        string status = Get(d, "status"), fp = Get(d, "fingerprint"), names = Get(d, "names");
        changedKey = false; seen = ""; SetOn(trust, false);
        if (status == "ok") { Say("Connected to the approved server (" + fp + "). Folder: " + Get(d, "folder"), Ember); ListFolder(); }
        else if (status == "new-server")
        {
            seen = fp; SetOn(trust, true);
            if (Ftps)
                Say("Its certificate doesn't check out for this host name" + (names != "" ? "; it is for " + names : "") +
                    ". If your host gives that name, put it in Host. Or compare this and Trust:\n" + fp, Ink);
            else
                Say("First connection to this server. Its fingerprint:\n" + fp + "\nCompare it with the one your host gives, then Trust.", Ink);
        }
        else if (status == "changed")
        {
            seen = fp; changedKey = true; SetOn(trust, true);
            Say("Refused: this server's " + (Ftps ? "certificate" : "key") + " is not the one you approved, so nothing was sent to it. " +
                "Ask your host whether they changed it.\nNow: " + fp, Gold);
        }
        else Say(d == null ? "The worker didn't answer." : Get(d, "message"), Gold);
    }

    void Trust()
    {
        string ask = (changedKey ? "This server's " + (Ftps ? "certificate" : "key") + " CHANGED since you approved it.\n\nOnly trust the new one if " +
                      "your host confirms they changed it.\n\n" : "Trust this server?\n\n") + "Fingerprint: " + seen +
                     "\n\nOnly if it matches the one your host gives. After this, any other from it is refused.";
        if (ThemedBox.Show(this, ask, "Firestarter: hosting", MessageBoxButtons.YesNo,
                changedKey ? MessageBoxIcon.Warning : MessageBoxIcon.Question, MessageBoxDefaultButton.Button2) != DialogResult.Yes) return;
        string fp = seen;
        SetOn(trust, false);
        if (offline) return;
        ThreadPool.QueueUserWorkItem(_ =>
        {
            var t = Json(FirestarterApp.Run("sftp-trust " + Q(fp)));
            var got = t != null && t.ContainsKey("trusted") ? Json(FirestarterApp.Run("sftp-check")) : null;
            var now = Json(FirestarterApp.Run("sftp-show"));
            try { BeginInvoke((Action)(() => {
                TakeTrusted(now);
                if (got != null) ShowCheck(got);
                else Say("Not trusted: " + (t != null ? Get(t, "error") : "the worker didn't answer"), Gold);
            })); } catch { }
        });
    }

    void ListFolder()
    {
        if (offline) return;
        list.Items.Clear(); list.Items.Add("Loading…");
        ThreadPool.QueueUserWorkItem(_ =>
        {
            var d = Json(FirestarterApp.Run("sftp-list"));
            try { BeginInvoke((Action)(() => FillList(d))); } catch { }
        });
    }

    void FillList(Dictionary<string, object> d)
    {
        list.Items.Clear();
        if (d == null || !d.ContainsKey("entries")) { list.Items.Add("Couldn't list it: " + Get(d, "error")); return; }
        foreach (var o in (System.Collections.ArrayList)d["entries"])
        {
            var e = (Dictionary<string, object>)o;
            bool isFolder = Get(e, "folder") == "True";
            list.Items.Add((isFolder ? "[folder]  " : "") + Get(e, "name") + (isFolder ? "" : "   " + Get(e, "size") + " bytes") +
                           "   " + Get(e, "modified"));
        }
        if (list.Items.Count == 0) list.Items.Add("(empty folder)");
        if (Get(d, "cut") == "True") list.Items.Add("… more not shown");
    }
}

// "Trusted servers": the servers approved in the hosting window. Removing one (after a yes; No is the default) only makes
// Firestarter ask about that server again; nothing changes on the server or in Passwords and keys.
class TrustedForm : Form
{
    readonly ListBox list = new ListBox();
    readonly Label result = new Label();
    readonly Button remove = new Button(), close = new Button();
    readonly List<string> names = new List<string>();
    public Dictionary<string, object> Trusted;           // what's left, for the hosting window
    readonly bool offline;

    public TrustedForm(Dictionary<string, object> trusted, bool offline)
    {
        this.offline = offline; Trusted = trusted;
        Color ink = Theme.Ink, fill = Theme.Fill, line = Theme.Line;
        Text = "Firestarter: trusted servers";
        try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }
        StartPosition = FormStartPosition.CenterParent;
        BackColor = Theme.Bg; ForeColor = ink;
        Font = new Font("Segoe UI", 10f);
        list.SetBounds(16, 16, 528, 150); list.HorizontalScrollbar = true;
        list.BackColor = fill; list.ForeColor = ink; list.BorderStyle = BorderStyle.FixedSingle;
        Controls.Add(list);
        result.SetBounds(16, 174, 528, 44); result.ForeColor = Theme.Gold;
        Controls.Add(result);
        remove.Text = "Remove…"; remove.SetBounds(16, 224, 130, 32);
        close.Text = "Close"; close.SetBounds(444, 224, 100, 32);
        foreach (var b in new[] { remove, close })
        {
            b.FlatStyle = FlatStyle.Flat; b.FlatAppearance.BorderColor = line; b.BackColor = fill; b.ForeColor = ink;
            Controls.Add(b);
        }
        remove.Click += (s, e) => Remove();
        close.Click += (s, e) => Close();
        CancelButton = close;
        ClientSize = new Size(560, 270);
        AutoAnchor.Fit(this, true);
        Fill();
    }

    void Fill()
    {
        list.Items.Clear(); names.Clear();
        if (Trusted != null)
            foreach (var t in Trusted)
            {
                names.Add(t.Key);
                string shown = t.Key.StartsWith("ftps:") ? "FTPS  " + t.Key.Substring(5) : "SFTP  " + t.Key;
                list.Items.Add(shown + "   " + Convert.ToString(t.Value));
            }
        if (names.Count == 0) result.Text = "No trusted servers.";
    }

    void Remove()
    {
        int i = list.SelectedIndex;
        if (i < 0) { result.Text = "Pick a server in the list first."; return; }
        string server = names[i];
        if (ThemedBox.Show(this, "Stop trusting this server?\n\n" + Convert.ToString(list.Items[i]) +
                "\n\nFirestarter will ask again the next time you connect to it.", "Firestarter: trusted servers",
                MessageBoxButtons.YesNo, MessageBoxIcon.Question, MessageBoxDefaultButton.Button2) != DialogResult.Yes) return;
        if (offline) return;
        string o;
        try { o = FirestarterApp.Run("sftp-forget \"" + server.Replace("\"", "") + "\""); } catch (Exception ex) { o = ex.Message; }
        if (!o.Contains("\"forgot\"")) { result.Text = "Not removed: " + o; return; }
        Trusted.Remove(server);
        result.Text = "Removed.";
        Fill();
    }
}
#endif

#if !SMITHY
// "Site setup" window: a couple of plain questions and the popular extensions for the chosen
// site (from site_profiles.json), each with a one-line note. Save writes them to worker.json
// ("worker.py setup-save"); Firestarter tells its model what the site has. Nothing touches
// the website. An add-on (needs ...) ticks its main extension, and unticking the main one
// unticks the add-on.
class SiteSetupForm : Form
{
    static Color Bg { get { return Theme.Bg; } }
    static Color Ink { get { return Theme.Ink; } }
    static Color Dim { get { return Theme.Dim; } }
    static Color Ember { get { return Theme.Accent; } }
    static Color Gold { get { return Theme.Gold; } }
    static Color PurpleFill { get { return Theme.Fill; } }
    static Color PurpleLine { get { return Theme.Line; } }

    readonly string site;
    readonly Panel body = new Panel();
    readonly Label result = new Label();
    readonly Button save = new Button(), cancel = new Button();
    readonly Dictionary<string, List<RadioButton>> answers = new Dictionary<string, List<RadioButton>>();
    readonly Dictionary<string, CheckBox> ticks = new Dictionary<string, CheckBox>();
    readonly Dictionary<string, string> needs = new Dictionary<string, string>();
    TextBox other;
    bool linking;

    public SiteSetupForm(string site)
    {
        this.site = site;
        Text = "Firestarter: site setup";
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false; MinimizeBox = false;
        StartPosition = FormStartPosition.CenterParent;
        ClientSize = new Size(520, 640);
        AutoAnchor.Fit(this, true);
        BackColor = Bg; ForeColor = Ink;
        Font = new Font("Segoe UI", 10f);

        body.SetBounds(0, 0, 520, 570);
        body.AutoScroll = true;
        Controls.Add(body);
        result.SetBounds(16, 574, 488, 22); result.ForeColor = Gold;
        Controls.Add(result);
        Style(save, "Save", 16, 598, 150);
        save.Enabled = false;
        save.Click += (s, e) => Save();
        Style(cancel, "Cancel", 404, 598, 100);
        cancel.Click += (s, e) => Close();
        // the docs of the extensions ticked (and saved) here, into the shared library (ext_docs.py; Nov 16)
        var docs = new Button();
        Style(docs, "Download docs\u2026", 182, 598, 160);
        docs.Click += (s, e) => { using (var d = new DocsForm(site)) d.ShowDialog(this); };
        AddLabel("Loading\u2026", 16, 16, 480, Dim);
        ThreadPool.QueueUserWorkItem(_ =>
        {
            Dictionary<string, object> m = null;
            try { m = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(FirestarterApp.Run("setup-get " + site)); } catch { }
            try { BeginInvoke((Action)(() => Fill(m))); } catch { }
        });
    }

    void Style(Button b, string text, int x, int y, int w)
    {
        b.Text = text; b.SetBounds(x, y, w, 32);
        b.FlatStyle = FlatStyle.Flat;
        b.FlatAppearance.BorderColor = PurpleLine;
        b.BackColor = PurpleFill; b.ForeColor = Ink;
        Controls.Add(b);
    }

    Label AddLabel(string text, int x, int y, int w, Color c, bool bold = false, float size = 10f)
    {
        var l = new Label();
        l.Text = text; l.ForeColor = c;
        l.Font = new Font("Segoe UI", size, bold ? FontStyle.Bold : FontStyle.Regular);
        l.MaximumSize = new Size(w, 0); l.AutoSize = true;
        l.Location = new Point(x, y);
        body.Controls.Add(l);
        return l;
    }

    static string Get(Dictionary<string, object> s, string k)
    {
        return s != null && s.ContainsKey(k) && s[k] != null ? Convert.ToString(s[k]) : "";
    }

    void Fill(Dictionary<string, object> m)
    {
        body.Controls.Clear();
        if (m == null) { AddLabel("Couldn't read the setup (try  worker.py setup-get  in PowerShell).", 16, 16, 480, Gold); return; }
        int y = 14;
        y = AddLabel(Get(m, "title") + " site setup", 16, y, 480, Ember, true, 13f).Bottom + 4;
        y = AddLabel("Tick what your site has. Firestarter uses this to write the right way. " +
                     "Nothing is sent to your site.", 16, y, 480, Dim).Bottom + 14;

        foreach (var o in (System.Collections.ArrayList)m["questions"])
        {
            var q = (Dictionary<string, object>)o;
            string key = Get(q, "key"), value = Get(q, "value");
            y = AddLabel(Get(q, "ask"), 16, y, 480, Ink, true).Bottom + 2;
            y = AddLabel(Get(q, "why"), 16, y, 480, Dim).Bottom + 4;
            var group = new List<RadioButton>();
            var row = new FlowLayoutPanel();
            row.Location = new Point(16, y); row.Size = new Size(480, 30); row.WrapContents = false;
            foreach (var opt in (System.Collections.ArrayList)q["options"])
            {
                var pair = (System.Collections.ArrayList)opt;
                var r = new RadioButton();
                r.Text = Convert.ToString(pair[1]); r.Tag = Convert.ToString(pair[0]);
                r.ForeColor = Ink; r.AutoSize = true; r.Margin = new Padding(0, 4, 18, 0);
                r.Checked = Convert.ToString(pair[0]) == value;
                group.Add(r); row.Controls.Add(r);
            }
            body.Controls.Add(row);
            answers[key] = group;
            y += 40;
        }

        y = AddLabel("Extensions you have", 16, y, 480, Ink, true).Bottom + 2;
        y = AddLabel("Tick the ones installed on this site.", 16, y, 480, Dim).Bottom + 8;
        foreach (var o in (System.Collections.ArrayList)m["extensions"])
        {
            var x = (Dictionary<string, object>)o;
            string key = Get(x, "key");
            var t = new CheckBox();
            t.Text = Get(x, "name"); t.ForeColor = Ink; t.AutoSize = true;
            t.Checked = Get(x, "on") == "True";
            t.Location = new Point(16, y);
            t.CheckedChanged += (s, e) => Linked(key);
            body.Controls.Add(t);
            ticks[key] = t;
            if (Get(x, "needs") != "") needs[key] = Get(x, "needs");
            y = AddLabel(Get(x, "note"), 36, t.Bottom, 460, Dim).Bottom + 8;
        }

        y = AddLabel("Other extensions (optional)", 16, y + 4, 480, Ink, true).Bottom + 4;
        other = new TextBox();
        other.Text = Get(m, "other"); other.MaxLength = 200;
        other.BackColor = PurpleFill; other.ForeColor = Ink; other.BorderStyle = BorderStyle.FixedSingle;
        other.SetBounds(16, y, 470, 26);
        body.Controls.Add(other);
        y = other.Bottom + 14;

        var adv = new LinkLabel();
        adv.Text = "Advanced: add extensions to this list in site_profiles.json";
        adv.LinkColor = Dim; adv.ActiveLinkColor = Ember; adv.AutoSize = true;
        adv.Location = new Point(16, y);
        adv.LinkClicked += (s, e) => OpenList();
        body.Controls.Add(adv);
        var pad = new Label(); pad.SetBounds(16, adv.Bottom + 8, 10, 8); body.Controls.Add(pad);
        save.Enabled = true;
    }

    // an add-on ticks its main extension; unticking the main one unticks its add-ons
    void Linked(string key)
    {
        if (linking) return;
        linking = true;
        if (ticks[key].Checked && needs.ContainsKey(key) && ticks.ContainsKey(needs[key])) ticks[needs[key]].Checked = true;
        if (!ticks[key].Checked)
            foreach (var n in needs) if (n.Value == key && ticks.ContainsKey(n.Key)) ticks[n.Key].Checked = false;
        linking = false;
    }

    static void OpenList()
    {
        string path = Path.Combine(FirestarterApp.AgentDir, "site_profiles.json");
        string npp = @"C:\Program Files\Notepad++\notepad++.exe";
        try { Process.Start(File.Exists(npp) ? npp : "explorer.exe", "\"" + path + "\""); } catch { }
    }

    void Save()
    {
        var a = new Dictionary<string, object>();
        foreach (var q in answers)
            foreach (var r in q.Value) if (r.Checked) a[q.Key] = (string)r.Tag;
        var on = new List<string>();
        foreach (var t in ticks) if (t.Value.Checked) on.Add(t.Key);
        var data = new Dictionary<string, object> { { "answers", a }, { "installed", on }, { "other", other == null ? "" : other.Text } };
        string file = Path.Combine(Path.GetTempPath(), "firestarter-site-setup.json");
        save.Enabled = false;
        result.Text = "Saving\u2026";
        ThreadPool.QueueUserWorkItem(_ =>
        {
            string o = "";
            try
            {
                File.WriteAllText(file, new JavaScriptSerializer().Serialize(data), new System.Text.UTF8Encoding(false));
                o = FirestarterApp.Run("setup-save " + site + " \"" + file + "\"").Trim();
            }
            catch (Exception ex) { o = ex.Message; }
            finally { try { File.Delete(file); } catch { } }
            try { BeginInvoke((Action)(() => {
                if (o.StartsWith("saved")) { DialogResult = DialogResult.OK; Close(); }
                else { result.Text = "Not saved: " + (o == "" ? "try  worker.py setup-save  in PowerShell" : o); save.Enabled = true; }
            })); } catch { }
        });
    }
}

// "Download docs" (the user, Nov 16): the official docs of the extensions saved in Site setup, into the
// shared library on this PC (library\<site>\extensions\<name>, ext_docs.py), which Othos and Firestarter
// both search. Only the ones the user ticks here; public pages only, the site's own docs folder only.
class DocsForm : Form
{
    static Color Bg { get { return Theme.Bg; } }
    static Color Ink { get { return Theme.Ink; } }
    static Color Dim { get { return Theme.Dim; } }
    static Color Ember { get { return Theme.Accent; } }
    static Color Gold { get { return Theme.Gold; } }
    static Color PurpleFill { get { return Theme.Fill; } }
    static Color PurpleLine { get { return Theme.Line; } }
    static Color PurpleHover { get { return Theme.Hover; } }
    static readonly JavaScriptSerializer Json = new JavaScriptSerializer();

    readonly string site;
    readonly Panel list = new Panel();
    readonly Label status = new Label();
    readonly Button go = new Button(), close = new Button();
    readonly Dictionary<string, CheckBox> ticks = new Dictionary<string, CheckBox>();
    readonly Dictionary<string, string> names = new Dictionary<string, string>();
    Process job;
    bool stopping;

    public DocsForm(string site)
    {
        this.site = site;
        Text = FirestarterApp.Name + ": download docs";
        FormBorderStyle = FormBorderStyle.FixedDialog; MaximizeBox = false; MinimizeBox = false;
        StartPosition = FormStartPosition.CenterParent; ShowInTaskbar = false;
        try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }
        BackColor = Bg; ForeColor = Ink; Font = new Font("Segoe UI", 10f);
        ClientSize = new Size(500, 460);

        var stripe = new Panel(); stripe.BackColor = Ember; stripe.SetBounds(0, 0, 6, 460); Controls.Add(stripe);
        var head = new Label(); head.Text = "Download the docs of your extensions"; head.ForeColor = Ember;
        head.Font = new Font("Segoe UI Semibold", 12f); head.SetBounds(22, 14, 460, 26); Controls.Add(head);
        var why = new Label(); why.ForeColor = Dim; why.SetBounds(22, 42, 460, 84);
        why.Text = "The makers' own documentation, kept on this PC so Othos and Firestarter can look things up " +
                   "without the internet. Public pages only, one every 2 seconds. Copyrighted: for your own use, never shared. " +
                   "These are the extensions saved in Site setup.";
        Controls.Add(why);
        list.SetBounds(22, 130, 460, 228); list.AutoScroll = true; list.BackColor = Bg; Controls.Add(list);
        status.SetBounds(22, 364, 460, 46); status.ForeColor = Dim; Controls.Add(status);
        Button(go, "Download", 22, 416, 150, true); go.Enabled = false; go.Click += (s, e) => Start();
        Button(close, "Close", 382, 416, 100, false); close.Click += (s, e) => Close();
        CancelButton = close;                               // Escape closes (and stops a download)
        AutoAnchor.Fit(this, true);
        LoadList();
    }

    void Button(Button b, string text, int x, int y, int w, bool main)
    {
        b.Text = text; b.SetBounds(x, y, w, 32); b.FlatStyle = FlatStyle.Flat;
        b.FlatAppearance.BorderColor = main ? Ember : PurpleLine; b.FlatAppearance.MouseOverBackColor = PurpleHover;
        b.BackColor = PurpleFill; b.ForeColor = Ink; Controls.Add(b);
    }

    static string S(Dictionary<string, object> d, string k)
    { return d != null && d.ContainsKey(k) && d[k] != null ? Convert.ToString(d[k]) : ""; }

    void LoadList()
    {
        status.Text = "Reading the list…";
        ThreadPool.QueueUserWorkItem(_ =>
        {
            System.Collections.ArrayList rows = null;
            try { rows = Json.Deserialize<System.Collections.ArrayList>(FirestarterApp.RunScript("ext_docs.py list " + site)); } catch { }
            try { BeginInvoke((Action)(() => Fill(rows))); } catch { }
        });
    }

    void Fill(System.Collections.ArrayList rows)
    {
        list.Controls.Clear(); ticks.Clear();
        if (rows == null) { status.ForeColor = Gold; status.Text = "Couldn't read the list (try  ext_docs.py list " + site + "  in PowerShell)."; return; }
        if (rows.Count == 0) { status.ForeColor = Dim; status.Text = "No extensions with docs are saved in Site setup yet. Tick them there, Save, then come back."; return; }
        int y = 0;
        foreach (var o in rows)
        {
            var r = (Dictionary<string, object>)o;
            string key = S(r, "key"); int pages = 0; int.TryParse(S(r, "pages"), out pages);
            var t = new CheckBox(); t.AutoSize = true; t.ForeColor = Ink; t.Location = new Point(0, y);
            t.Text = S(r, "name"); t.Checked = pages == 0;            // the ones not downloaded yet
            t.CheckedChanged += (s, e) => go.Enabled = job == null && AnyTicked();
            list.Controls.Add(t); ticks[key] = t; names[key] = S(r, "name");
            var n = new Label(); n.AutoSize = true; n.ForeColor = Dim; n.Location = new Point(20, t.Bottom);
            n.Text = pages == 0 ? "Not downloaded yet" : pages + " pages in the library (tick to fetch again)";
            list.Controls.Add(n);
            y = n.Bottom + 8;
        }
        status.ForeColor = Dim; status.Text = "Tick the ones you want, then Download.";
        go.Enabled = AnyTicked();
    }

    bool AnyTicked() { foreach (var t in ticks.Values) if (t.Checked) return true; return false; }

    void Start()
    {
        var keys = new List<string>();
        foreach (var t in ticks) if (t.Value.Checked) keys.Add(t.Key);
        go.Enabled = false; stopping = false;
        foreach (var t in ticks.Values) t.Enabled = false;
        ThreadPool.QueueUserWorkItem(_ =>
        {
            var said = new List<string>();
            foreach (var key in keys)
            {
                if (stopping) break;
                string name = names[key], final = null; bool ok = false;
                // the user ticked it and pressed Download: that's the approval docs_fetch needs
                var p = FirestarterApp.Start("ext_docs.py fetch " + site + " " + key + " --approved");
                job = p;
                string line;
                while ((line = p.StandardOutput.ReadLine()) != null)
                {
                    Dictionary<string, object> ev = null;
                    try { ev = Json.Deserialize<Dictionary<string, object>>(line); } catch { }
                    if (ev == null) continue;
                    string kind = S(ev, "event");
                    if (kind == "progress") { string st = S(ev, "status"), done = S(ev, "done");
                        try { BeginInvoke((Action)(() => { status.ForeColor = Dim; status.Text = name + ": " + done + " pages so far. " + st; })); } catch { } }
                    else if (kind == "done") { ok = true; final = name + ": " + S(ev, "pages") + " pages" +
                        (S(ev, "cut") == "True" ? " (the first ones; the docs are longer)" : "") +
                        (S(ev, "blocked") != "" ? ". " + S(ev, "blocked") : ""); }
                    else if (kind == "error") final = name + ": " + S(ev, "message");
                }
                p.WaitForExit();
                said.Add(final ?? (name + ": stopped."));
                if (!ok && stopping) break;
            }
            job = null;
            try { BeginInvoke((Action)(() => {
                status.ForeColor = Ember; status.Text = string.Join("  ", said.ToArray());
                foreach (var t in ticks.Values) t.Enabled = true;
                if (!stopping) LoadList(); else go.Enabled = AnyTicked();
            })); } catch { }
        });
    }

    protected override void OnFormClosing(FormClosingEventArgs e)
    {
        stopping = true;
        var p = job;
        if (p != null && !p.HasExited)
            try { var k = new ProcessStartInfo("taskkill", "/PID " + p.Id + " /T /F"); k.CreateNoWindow = true; k.UseShellExecute = false; Process.Start(k).WaitForExit(10000); } catch { }
        base.OnFormClosing(e);
    }
}
#endif

#if !SMITHY
// "New site build" window (the user, Nov 16): what the site is for (informational, blog, eCommerce), the kinds of site
// with an explanation and a comparison for each use (site_builds.json, each outside claim with its source and date),
// a few questions, then the plan for a yes. Only after Yes is anything queued (worker.py build-start --approved).
// Kinds not built yet are shown, greyed, with the reason.
class SiteBuildForm : Form
{
    static Color Bg { get { return Theme.Bg; } }
    static Color Ink { get { return Theme.Ink; } }
    static Color Dim { get { return Theme.Dim; } }
    static Color Ember { get { return Theme.Accent; } }
    static Color Gold { get { return Theme.Gold; } }
    static Color Good { get { return Theme.Good; } }
    static Color PurpleFill { get { return Theme.Fill; } }
    static Color PurpleLine { get { return Theme.Line; } }
    static Color PurpleHover { get { return Theme.Hover; } }
    static readonly JavaScriptSerializer Json = new JavaScriptSerializer();

    readonly Panel body = new Panel();
    readonly Label status = new Label();
    readonly Button planButton = new Button(), close = new Button();
    readonly List<RadioButton> useButtons = new List<RadioButton>(), typeButtons = new List<RadioButton>();
    readonly Dictionary<string, List<Label>> fitLabels = new Dictionary<string, List<Label>>();
    Dictionary<string, object> info;
    TextBox name, about, pages, look, notes;
    // Joomla only: the admin account. The password is typed here, sent once to the build on its STDIN, then cleared;
    // it's never saved, logged or put on a command line.
    readonly Panel joomlaPanel = new Panel();
    // parts of the page shown for some kinds only; while one is hidden, what follows it moves up into its place
    Control[] pagesPart;
    int pagesHeight;
    bool joomlaShown, pagesShown = true;
    TextBox adminUser, adminEmail, pass1, pass2;
    readonly Button sitesButton = new Button(), openButton = new Button();
    string builtUrl = "";
    bool building;

    readonly string wanted;                                   // the kind of site picked before the window opened

    public SiteBuildForm() : this(null) { }

    public SiteBuildForm(string type)
    {
        wanted = type;
        Text = FirestarterApp.Name + ": new site build";
        FormBorderStyle = FormBorderStyle.FixedDialog; MaximizeBox = false; MinimizeBox = false;
        StartPosition = FormStartPosition.CenterParent; ShowInTaskbar = false;
        try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }
        BackColor = Bg; ForeColor = Ink; Font = new Font("Segoe UI", 10f);
        ClientSize = new Size(640, 640);
        var stripe = new Panel(); stripe.BackColor = Ember; stripe.SetBounds(0, 0, 6, 640); Controls.Add(stripe);
        body.SetBounds(6, 0, 634, 560); body.AutoScroll = true; body.BackColor = Bg; Controls.Add(body);
        status.SetBounds(22, 562, 600, 30); status.ForeColor = Dim; Controls.Add(status);
        Btn(planButton, "Show the plan…", 22, 596, 170, true); planButton.Enabled = false;
        planButton.Click += (s, e) => ShowPlan();
        Btn(close, "Close", 522, 596, 100, false); close.Click += (s, e) => Close();
        // the Joomla sites made on this PC: start, stop, open (joomla_stack.py)
        Btn(sitesButton, "Your Joomla sites…", 202, 596, 170, false);
        sitesButton.Click += (s, e) => { using (var d = new JoomlaSitesForm()) d.ShowDialog(this); };
        Btn(openButton, "Open the site", 382, 596, 130, true); openButton.Visible = false;
        openButton.Click += (s, e) => { if (builtUrl.StartsWith("http://127.0.0.1:")) try { Process.Start(builtUrl); } catch { } };
        CancelButton = close;                                    // Escape closes; nothing is made
        AutoAnchor.Fit(this, true);
        Label(body, "Loading…", 16, 16, 580, Dim);
        ThreadPool.QueueUserWorkItem(_ =>
        {
            Dictionary<string, object> d = null;
            try { d = Json.Deserialize<Dictionary<string, object>>(FirestarterApp.Run("build-info")); } catch { }
            try { BeginInvoke((Action)(() => Fill(d))); } catch { }
        });
    }

    internal static void ReadableWhenOff(Button b)
    {
        b.Paint += (s, e) =>
        {
            if (b.Enabled) return;
            var r = b.ClientRectangle; r.Inflate(-2, -2);
            using (var back = new SolidBrush(b.BackColor)) e.Graphics.FillRectangle(back, r);
            TextRenderer.DrawText(e.Graphics, b.Text, b.Font, r, Theme.Dim, TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter);
        };
    }

    void Btn(Button b, string text, int x, int y, int w, bool main)
    {
        ReadableWhenOff(b);
        b.Text = text; b.SetBounds(x, y, w, 32); b.FlatStyle = FlatStyle.Flat;
        b.FlatAppearance.BorderColor = main ? Ember : PurpleLine; b.FlatAppearance.MouseOverBackColor = PurpleHover;
        b.BackColor = PurpleFill; b.ForeColor = Ink; Controls.Add(b);
    }

    static Label Label(Control parent, string text, int x, int y, int w, Color c, bool bold = false, float size = 10f)
    {
        var l = new Label(); l.Text = text; l.ForeColor = c; l.AutoSize = true; l.MaximumSize = new Size(w, 0);
        l.Font = new Font("Segoe UI", size, bold ? FontStyle.Bold : FontStyle.Regular);
        l.Location = new Point(x, y); parent.Controls.Add(l); return l;
    }

    static string S(Dictionary<string, object> d, string k)
    { return d != null && d.ContainsKey(k) && d[k] != null ? Convert.ToString(d[k]) : ""; }

    TextBox Field(string ask, string hint, ref int y, bool multi)
    {
        y = Label(body, ask, 16, y, 580, Ink, true).Bottom + 2;
        if (hint != "") y = Label(body, hint, 16, y, 580, Dim).Bottom + 2;
        var t = new TextBox(); t.Multiline = multi; t.BackColor = PurpleFill; t.ForeColor = Ink;
        t.BorderStyle = BorderStyle.FixedSingle; t.SetBounds(16, y, 580, multi ? 54 : 26);
        if (multi) t.ScrollBars = ScrollBars.Vertical;
        body.Controls.Add(t); y = t.Bottom + 12; return t;
    }

    void Fill(Dictionary<string, object> d)
    {
        body.Controls.Clear();
        info = d;
        if (d == null) { Label(body, "Couldn't read the list (try  worker.py build-info  in PowerShell).", 16, 16, 580, Gold); return; }
        int y = 14;
        y = Label(body, "New site build", 16, y, 580, Ember, true, 13f).Bottom + 4;
        y = Label(body, "Firestarter builds a site on this PC from your answers. You see the plan first, and nothing " +
                        "is made before your yes. Nothing goes online.", 16, y, 580, Dim).Bottom + 12;

        y = Label(body, "1. What is the site for?", 16, y, 580, Ink, true).Bottom + 4;
        var uses = (System.Collections.ArrayList)d["uses"];
        foreach (var o in uses)
        {
            var u = (Dictionary<string, object>)o;
            var r = new RadioButton(); r.Text = S(u, "name"); r.Tag = u; r.ForeColor = Ink; r.AutoSize = true;
            r.Location = new Point(16, y); r.CheckedChanged += (s, e) => { if (((RadioButton)s).Checked) UseChosen(); };
            body.Controls.Add(r); useButtons.Add(r); OwnGroup(useButtons, r);
            y = Label(body, S(u, "about"), 36, r.Bottom, 560, Dim).Bottom + 6;
        }

        y = Label(body, "2. Which kind of site?", 16, y + 8, 580, Ink, true).Bottom + 2;
        y = Label(body, "How each kind fits each use. Lines about other makers name their page, checked " + S(d, "checked") + ".",
                  16, y, 580, Dim).Bottom + 6;
        foreach (var o in (System.Collections.ArrayList)d["types"])
        {
            var t = (Dictionary<string, object>)o;
            bool can = S(t, "can") == "True";
            if (can)
            {
                var r = new RadioButton(); r.Text = S(t, "name"); r.Tag = t; r.AutoSize = true; r.ForeColor = Ink;
                r.Font = new Font("Segoe UI", 10f, FontStyle.Bold);
                r.Location = new Point(16, y); r.CheckedChanged += (s, e) => Ready();
                body.Controls.Add(r); typeButtons.Add(r); OwnGroup(typeButtons, r);
                if (wanted != null && S(t, "key") == wanted) BeginInvoke((Action)(() => r.PerformClick()));
                y = r.Bottom;
                if (S(t, "key") == "joomla")       // its admin account opens right here, under the button
                {
                    AddHidden(joomlaPanel, y);
                }
            }
            else   // not pickable yet: plain dim text (a disabled radio button draws its text etched and hard to read)
                y = Label(body, S(t, "name"), 34, y + 2, 560, Dim, true).Bottom;
            if (!can) y = Label(body, S(t, "why"), 36, y, 560, Gold).Bottom;
            y = Label(body, S(t, "about"), 36, y, 560, Dim).Bottom;
            y = Label(body, "Needs: " + S(t, "needs"), 36, y, 560, Dim).Bottom + 2;
            var fits = (Dictionary<string, object>)t["uses"];
            var mine = new List<Label>();
            foreach (var uo in uses)
            {
                var u = (Dictionary<string, object>)uo; var c = (Dictionary<string, object>)fits[S(u, "key")];
                string fit = S(c, "fit");
                string word = fit == "good" ? "✔ Good" : fit == "some" ? "◐ Partly" : "✖ No";
                var l = Label(body, word + "  for " + S(u, "name") + ": " + S(c, "line"), 36, y, 560,
                              fit == "good" ? Good : fit == "some" ? Ink : Gold);
                l.Tag = S(u, "key"); mine.Add(l); y = l.Bottom;
                string src = S(c, "source");
                if (src.StartsWith("https://"))
                {
                    var link = new LinkLabel(); link.Text = "Source: " + new Uri(src).Host; link.AutoSize = true;
                    link.LinkColor = Dim; link.ActiveLinkColor = Ember; link.Location = new Point(56, y);
                    link.LinkClicked += (s, e) => { try { Process.Start(src); } catch { } };   // opens in the user's browser
                    body.Controls.Add(link); y = link.Bottom;
                }
            }
            fitLabels[S(t, "key")] = mine;
            y += 10;
        }

        y = Label(body, "3. About the site", 16, y + 4, 580, Ink, true).Bottom + 6;
        name = Field("Its name", "", ref y, false);
        int first = body.Controls.Count, top = y;
        about = Field("What it's for", "A few words: what you do, who it's for. Only what you write here is used for facts.", ref y, true);
        pages = Field("Pages", "Separated by commas. Suggested for the use you picked; change as you like (up to 8).", ref y, false);
        look = Field("The look (optional)", "Colours and feel, e.g. warm and calm, dark green and cream.", ref y, false);
        notes = Field("Anything else (optional)", "Opening hours, what to say on Contact, and so on. [CHECK] notes mark anything missing.", ref y, true);
        pagesPart = new Control[body.Controls.Count - first];     // the plain site's own questions
        for (int i = 0; i < pagesPart.Length; i++) pagesPart[i] = body.Controls[first + i];
        pagesHeight = y - top;
        foreach (var t in new[] { name, about, pages }) t.TextChanged += (s, e) => Ready();

        // Joomla's own questions, shown only when Joomla is picked
        int jy = 4;
        jy = Label(joomlaPanel, "Your Joomla admin account", 16, jy, 580, Ink, true).Bottom + 2;
        jy = Label(joomlaPanel, "Kept only in your Joomla site on this PC. Firestarter never logs in to it.", 16, jy, 580, Dim).Bottom + 6;
        adminUser = JField("Admin username", ref jy, false);
        adminEmail = JField("Admin email (Joomla asks for one)", ref jy, false);
        pass1 = JField("Admin password (12 characters or more)", ref jy, true);
        pass2 = JField("The same password again", ref jy, true);
        foreach (var t in new[] { adminUser, adminEmail, pass1, pass2 }) t.TextChanged += (s, e) => Ready();
        joomlaPanel.Height = jy + 4;
        var pad = new Label(); pad.SetBounds(16, y, 10, 8); body.Controls.Add(pad);
        foreach (var r in typeButtons) r.CheckedChanged += (s, e) => { ShowParts(); Ready(); };
        status.Text = "Pick what the site is for and a kind of site, then answer the questions.";
    }

    TextBox JField(string ask, ref int y, bool secret)
    {
        y = Label(joomlaPanel, ask, 16, y, 580, Ink).Bottom + 2;
        var t = new TextBox(); t.BackColor = PurpleFill; t.ForeColor = Ink; t.BorderStyle = BorderStyle.FixedSingle;
        t.SetBounds(16, y, 360, 26); t.UseSystemPasswordChar = secret; t.MaxLength = secret ? 128 : 100;
        joomlaPanel.Controls.Add(t); y = t.Bottom + 8; return t;
    }

    bool IsJoomla() { return S(Chosen(typeButtons), "key") == "joomla"; }

    // A hidden panel gets its window handle now: without one it doesn't move when the form is scrolled, and would open
    // in the wrong place.
    void AddHidden(Panel p, int y)
    {
        p.SetBounds(0, y, 610, 10); p.BackColor = Bg; p.Visible = false;
        body.Controls.Add(p);
        var made = p.Handle;
    }

    // Joomla: its admin account under the button; none of the plain site's questions (what
    // it's for, pages, the look, anything else), since its pages are written in Joomla itself (articles, ZOO, a builder).
    void ShowParts()
    {
        bool joomla = IsJoomla();
        if (joomla != joomlaShown) { joomlaShown = joomla; Room(joomlaPanel, joomlaPanel.Height, joomla, joomlaPanel); }
        if (joomla == pagesShown) { pagesShown = !joomla; Room(pagesPart[0], pagesHeight, !joomla, pagesPart); }
    }

    // opens or closes a part's place: everything from its top down (but the part itself) moves by its height
    void Room(Control marker, int height, bool show, params Control[] part)
    {
        int from = marker.Top;
        body.SuspendLayout();
        foreach (Control c in body.Controls)
            if (c.Top >= from && Array.IndexOf(part, c) < 0 && !(c == joomlaPanel && !joomlaShown)) c.Top += show ? height : -height;
        foreach (var c in part) c.Visible = show;
        body.ResumeLayout(true);
    }

    bool JoomlaReady()
    {
        return adminUser != null && System.Text.RegularExpressions.Regex.IsMatch(adminUser.Text.Trim(), "^[A-Za-z0-9._-]{2,30}$") &&
               adminEmail.Text.Contains("@") && pass1.Text.Length >= 12 && pass1.Text == pass2.Text;
    }

    void UseChosen()
    {
        var u = Chosen(useButtons);
        if (u == null) return;
        string key = S(u, "key");
        foreach (var kv in fitLabels)
            foreach (var l in kv.Value) l.Font = new Font("Segoe UI", 10f, (string)l.Tag == key ? FontStyle.Bold : FontStyle.Regular);
        var list = new List<string>();
        foreach (var p in (System.Collections.ArrayList)u["pages"]) list.Add(Convert.ToString(p));
        pages.Text = string.Join(", ", list.ToArray());
        Ready();
    }

    // Round buttons in one container are one group for Windows, so a use and a kind of site unticked each other.
    // Each list is its own group: a click ticks this button and unticks only the others in its list.
    static void OwnGroup(List<RadioButton> group, RadioButton r)
    {
        r.AutoCheck = false;
        r.Click += (s, e) => { foreach (var o in group) if (o != r && o.Checked) o.Checked = false; r.Checked = true; };
    }

    static Dictionary<string, object> Chosen(List<RadioButton> group)
    {
        foreach (var r in group) if (r.Checked) return (Dictionary<string, object>)r.Tag;
        return null;
    }

    void Ready()
    {
        planButton.Enabled = !building && Chosen(useButtons) != null && Chosen(typeButtons) != null && name != null &&
                             name.Text.Trim().Length >= 2 &&
                             (IsJoomla() ? JoomlaReady() : about.Text.Trim().Split(' ').Length >= 3 && pages.Text.Trim() != "");
    }

    string Answers()
    {
        var list = new List<string>();
        foreach (var p in pages.Text.Split(',')) if (p.Trim() != "") list.Add(p.Trim());
        var a = new Dictionary<string, object> {
            { "type", S(Chosen(typeButtons), "key") }, { "use", S(Chosen(useButtons), "key") },
            { "name", name.Text.Trim() }, { "about", about.Text.Trim() }, { "pages", list },
            { "look", look.Text.Trim() }, { "notes", notes.Text.Trim() } };
        if (IsJoomla()) { a["admin_user"] = adminUser.Text.Trim(); a["admin_email"] = adminEmail.Text.Trim(); }   // never the password
        string file = Path.Combine(Path.GetTempPath(), "firestarter-site-build.json");
        File.WriteAllText(file, Json.Serialize(a), new System.Text.UTF8Encoding(false));
        return file;
    }

    void ShowPlan()
    {
        planButton.Enabled = false; status.ForeColor = Dim; status.Text = "Making the plan…";
        string file = Answers();
        ThreadPool.QueueUserWorkItem(_ =>
        {
            Dictionary<string, object> r = null;
            try { r = Json.Deserialize<Dictionary<string, object>>(FirestarterApp.Run("build-plan \"" + file + "\"")); } catch { }
            try { BeginInvoke((Action)(() => Decide(r, file))); } catch { }
        });
    }

    void Decide(Dictionary<string, object> r, string file)
    {
        Ready();
        if (r == null || S(r, "error") != "")
        {
            try { File.Delete(file); } catch { }
            status.ForeColor = Gold; status.Text = "No plan: " + (r == null ? "try  worker.py build-plan  in PowerShell" : S(r, "error"));
            return;
        }
        var a = ThemedBox.Show(this, S(r, "plan") + "\n\nBuild it?", FirestarterApp.Name + ": the plan",
                               MessageBoxButtons.YesNo, MessageBoxIcon.Question, MessageBoxDefaultButton.Button2);
        if (a != DialogResult.Yes) { try { File.Delete(file); } catch { } status.ForeColor = Dim; status.Text = "Not built. Change anything and show the plan again."; return; }
        if (IsJoomla()) { BuildJoomla(file); return; }
        status.Text = "Starting…";
        ThreadPool.QueueUserWorkItem(_ =>
        {
            Dictionary<string, object> s2 = null;
            try { s2 = Json.Deserialize<Dictionary<string, object>>(FirestarterApp.Run("build-start \"" + file + "\" --approved")); } catch { }
            finally { try { File.Delete(file); } catch { } }
            try { BeginInvoke((Action)(() => {
                if (s2 != null && S(s2, "task") != "")
                { status.ForeColor = Ember; status.Text = "Queued as Firestarter task " + S(s2, "task") + ". It writes the pages' words, then makes the site in drafts\\sites."; }
                else { status.ForeColor = Gold; status.Text = "Not started: " + (s2 == null ? "try  worker.py build-start  in PowerShell" : S(s2, "error")); }
            })); } catch { }
        });
    }

    // The Joomla build: downloads (checked), PHP and MariaDB, Joomla's installer, the user's password on STDIN, the site
    // started on 127.0.0.1; one JSON line per step (worker.py joomla-build).
    void BuildJoomla(string file)
    {
        building = true; Ready(); status.ForeColor = Dim; status.Text = "Starting the Joomla build…";
        string password = pass1.Text;
        pass1.Text = ""; pass2.Text = "";                     // not kept in the window
        var psi = new ProcessStartInfo(FirestarterApp.Py, "-u worker.py joomla-build \"" + file + "\" --approved");
        psi.WorkingDirectory = FirestarterApp.AgentDir; psi.UseShellExecute = false; psi.CreateNoWindow = true;
        psi.RedirectStandardInput = true; psi.RedirectStandardOutput = true;
        psi.StandardOutputEncoding = System.Text.Encoding.UTF8;
        psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
        ThreadPool.QueueUserWorkItem(_ =>
        {
            string final = null, url = ""; bool ok = false;
            try
            {
                using (var p = Process.Start(psi))
                {
                    p.StandardInput.WriteLine(password); p.StandardInput.Close();
                    password = null;
                    string line;
                    while ((line = p.StandardOutput.ReadLine()) != null)
                    {
                        Dictionary<string, object> ev = null;
                        try { ev = Json.Deserialize<Dictionary<string, object>>(line); } catch { }
                        if (ev == null) continue;
                        string kind = S(ev, "event");
                        if (kind == "progress")
                        {
                            string st = S(ev, "status"), done = S(ev, "done"), total = S(ev, "total");
                            if (done != "" && total != "" && total != "0")
                                st += string.Format("  {0:0} of {1:0} MB", double.Parse(done) / 1e6, double.Parse(total) / 1e6);
                            try { BeginInvoke((Action)(() => { status.ForeColor = Dim; status.Text = st; })); } catch { }
                        }
                        else if (kind == "done")
                        {
                            ok = true; url = S(ev, "url");
                            final = "Built and running at " + url + "  (admin: " + S(ev, "admin") + "). The steps are in " +
                                    "steps.html in its folder.";
                        }
                        else if (kind == "error") final = "Not built: " + S(ev, "error");
                    }
                    p.WaitForExit();
                }
            }
            catch (Exception ex) { final = "Not built: " + ex.Message; }
            finally { try { File.Delete(file); } catch { } }
            try { BeginInvoke((Action)(() => {
                building = false; Ready();
                status.ForeColor = ok ? Ember : Gold; status.Text = final ?? "Stopped.";
                if (ok) { builtUrl = url; openButton.Visible = true; }
            })); } catch { }
        });
    }
}

// "Your Joomla sites": the Joomla sites made on this PC (joomla_stack.py). Start runs one on 127.0.0.1, Stop stops
// it, Open opens it in the user's browser, Steps opens its steps.html. "Stop all" also stops the database. Only processes
// Firestarter started are ever stopped.
class JoomlaSitesForm : Form
{
    static Color Bg { get { return Theme.Bg; } }
    static Color Ink { get { return Theme.Ink; } }
    static Color Dim { get { return Theme.Dim; } }
    static Color Ember { get { return Theme.Accent; } }
    static Color Gold { get { return Theme.Gold; } }
    static Color PurpleFill { get { return Theme.Fill; } }
    static Color PurpleLine { get { return Theme.Line; } }
    static Color PurpleHover { get { return Theme.Hover; } }
    static readonly JavaScriptSerializer Json = new JavaScriptSerializer();
    readonly Panel list = new Panel();
    readonly Label status = new Label();

    public JoomlaSitesForm()
    {
        Text = FirestarterApp.Name + ": your Joomla sites";
        FormBorderStyle = FormBorderStyle.FixedDialog; MaximizeBox = false; MinimizeBox = false;
        StartPosition = FormStartPosition.CenterParent; ShowInTaskbar = false;
        try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch { }
        BackColor = Bg; ForeColor = Ink; Font = new Font("Segoe UI", 10f);
        ClientSize = new Size(560, 420);
        var stripe = new Panel(); stripe.BackColor = Ember; stripe.SetBounds(0, 0, 6, 420); Controls.Add(stripe);
        var head = new Label(); head.Text = "Your Joomla sites on this PC"; head.ForeColor = Ember;
        head.Font = new Font("Segoe UI Semibold", 12f); head.SetBounds(22, 12, 520, 26); Controls.Add(head);
        var why = new Label(); why.ForeColor = Dim; why.SetBounds(22, 40, 520, 40);
        why.Text = "Each runs only on this PC (127.0.0.1) while it's started. Stopping one doesn't delete anything.";
        Controls.Add(why);
        list.SetBounds(22, 84, 520, 260); list.AutoScroll = true; list.BackColor = Bg; Controls.Add(list);
        status.SetBounds(22, 348, 520, 22); status.ForeColor = Dim; Controls.Add(status);
        var stopAll = Btn("Stop all", 22, 376, 120, false);
        stopAll.Click += (s, e) => Do("joomla-stop", "Stopped every site and the database.");
        var close = Btn("Close", 442, 376, 100, false); close.Click += (s, e) => Close();
        CancelButton = close;
        AutoAnchor.Fit(this, true);
        LoadList();
    }

    Button Btn(string text, int x, int y, int w, bool main)
    {
        var b = new Button(); b.Text = text; b.SetBounds(x, y, w, 30); b.FlatStyle = FlatStyle.Flat;
        b.FlatAppearance.BorderColor = main ? Ember : PurpleLine; b.FlatAppearance.MouseOverBackColor = PurpleHover;
        b.BackColor = PurpleFill; b.ForeColor = Ink; Controls.Add(b); return b;
    }

    static string S(Dictionary<string, object> d, string k)
    { return d != null && d.ContainsKey(k) && d[k] != null ? Convert.ToString(d[k]) : ""; }

    void LoadList()
    {
        status.ForeColor = Dim; status.Text = "Reading the list…";
        ThreadPool.QueueUserWorkItem(_ =>
        {
            Dictionary<string, object> d = null;
            try { d = Json.Deserialize<Dictionary<string, object>>(FirestarterApp.Run("joomla-sites")); } catch { }
            try { BeginInvoke((Action)(() => Fill(d))); } catch { }
        });
    }

    void Fill(Dictionary<string, object> d)
    {
        list.Controls.Clear();
        if (d == null || !d.ContainsKey("sites")) { status.ForeColor = Gold; status.Text = "Couldn't read the list (try  worker.py joomla-sites)."; return; }
        var sites = (System.Collections.ArrayList)d["sites"];
        if (sites.Count == 0) { status.Text = "No Joomla sites yet: make one with New site build."; return; }
        int y = 0;
        foreach (var o in sites)
        {
            var s = (Dictionary<string, object>)o;
            string slug = S(s, "slug"), url = S(s, "url"), folder = S(s, "folder");
            bool on = S(s, "running") == "True";
            var l = new Label(); l.AutoSize = true; l.ForeColor = on ? Ember : Ink; l.Location = new Point(0, y);
            l.Text = S(s, "name") + "  (Joomla " + S(s, "joomla") + ")  " + (on ? "running at " + url : "stopped");
            list.Controls.Add(l); y = l.Bottom + 4;
            int x = 0;
            foreach (var label in on ? new[] { "Open", "Admin", "Stop", "Steps" } : new[] { "Start", "Steps" })
            {
                var b = new Button(); b.Text = label; b.SetBounds(x, y, 80, 28); b.FlatStyle = FlatStyle.Flat;
                b.FlatAppearance.BorderColor = PurpleLine; b.BackColor = PurpleFill; b.ForeColor = Ink;
                string act = label;
                b.Click += (s2, e2) =>
                {
                    if (act == "Open" && url.StartsWith("http://127.0.0.1:")) try { Process.Start(url); } catch { }
                    if (act == "Admin" && url.StartsWith("http://127.0.0.1:")) try { Process.Start(url + "administrator/"); } catch { }
                    if (act == "Steps") { string f = Path.Combine(folder, "steps.html"); if (File.Exists(f)) try { Process.Start(f); } catch { } else status.Text = "Its steps aren't written yet (the articles task is still running)."; }
                    if (act == "Start") Do("joomla-start \"" + slug + "\"", "Started.");
                    if (act == "Stop") Do("joomla-stop \"" + slug + "\"", "Stopped.");
                };
                list.Controls.Add(b); x += 88;
            }
            y += 40;
        }
        status.Text = "";
    }

    void Do(string args, string said)
    {
        status.ForeColor = Dim; status.Text = "Working…";
        ThreadPool.QueueUserWorkItem(_ =>
        {
            string o = "";
            try { o = FirestarterApp.Run(args); } catch (Exception ex) { o = ex.Message; }
            try { BeginInvoke((Action)(() => {
                status.ForeColor = o.Contains("\"error\"") ? Gold : Ember;
                status.Text = o.Contains("\"error\"") ? "Didn't work: " + o : said;
                LoadList();
            })); } catch { }
        });
    }
}

// "Check my PC" window: reads this PC's specs (Othos's system_specs.py, locally; nothing leaves
// the PC), shows Firestarter's advice for worker.json (worker_specs.py: local CPU models only,
// each with whether it fits), then asks "Apply these settings?". Apply backs up worker.json in
// state\backups first and changes only the advised settings.
class SpecsForm : Form
{
    static Color Bg { get { return Theme.Bg; } }
    static Color Ink { get { return Theme.Ink; } }
    static Color Dim { get { return Theme.Dim; } }
    static Color Gold { get { return Theme.Gold; } }
    static Color Green { get { return Theme.Good; } }
    static Color Red { get { return Theme.Red; } }
    static Color PurpleFill { get { return Theme.Fill; } }
    static Color PurpleLine { get { return Theme.Line; } }

    readonly Label pc = new Label(), question = new Label();
    readonly RichTextBox text = new RichTextBox();
    readonly Button yes = new Button(), no = new Button();
    public bool Applied;

    public SpecsForm(bool check = true)   // (false: the test harness fills it)
    {
        Text = "Firestarter: your PC";
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false; MinimizeBox = false;
        StartPosition = FormStartPosition.CenterParent;
        ClientSize = new Size(560, 520);
        AutoAnchor.Fit(this, true);
        BackColor = Bg; ForeColor = Ink;
        Font = new Font("Segoe UI", 10f);
        pc.SetBounds(16, 12, 528, 40); pc.ForeColor = Gold; pc.Text = "Checking your PC\u2026 (this reads its hardware only)";
        Controls.Add(pc);
        text.SetBounds(16, 56, 528, 316);
        text.ReadOnly = true; text.BorderStyle = BorderStyle.None;
        text.BackColor = Bg; text.ForeColor = Ink;
        Controls.Add(text);
        question.SetBounds(16, 376, 528, 96); question.ForeColor = Ink;
        Controls.Add(question);
        Style(yes, "Yes, apply", 300, 476, 120);
        Style(no, "Close", 428, 476, 116);
        yes.Visible = false;
        yes.Click += (s, e) => Apply();
        no.Click += (s, e) => Close();
        if (check) ThreadPool.QueueUserWorkItem(_ =>
        {
            string o;
            try { o = FirestarterApp.Run("specs-check"); } catch (Exception ex) { o = ex.Message; }
            try { BeginInvoke((Action)(() => Fill(o))); } catch { }
        });
    }

    void Style(Button b, string t, int x, int y, int w)
    {
        b.Text = t; b.SetBounds(x, y, w, 32);
        b.FlatStyle = FlatStyle.Flat;
        b.FlatAppearance.BorderColor = PurpleLine;
        b.BackColor = PurpleFill; b.ForeColor = Ink;
        Controls.Add(b);
    }

    static string Get(Dictionary<string, object> d, string k)
    {
        return d != null && d.ContainsKey(k) && d[k] != null ? Convert.ToString(d[k]) : "";
    }

    void Add(string t, Color c, bool bold)
    {
        text.SelectionStart = text.TextLength;
        text.SelectionColor = c;
        text.SelectionFont = new Font("Segoe UI", 10f, bold ? FontStyle.Bold : FontStyle.Regular);
        text.AppendText(t);
    }

    // (public for the test harness)
    public void Fill(string o)
    {
        Dictionary<string, object> m = null;
        try { m = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(o); } catch { }
        if (m == null || m.ContainsKey("error"))
        {
            pc.Text = "Couldn't check this PC.";
            question.Text = m != null ? Get(m, "error") : o.Trim();
            return;
        }
        pc.Text = Get(m, "pc");
        Add("Advice for Firestarter (it runs on the CPU, on this PC):\n\n", Dim, false);
        var advice = m.ContainsKey("advice") ? m["advice"] as System.Collections.ArrayList : null;
        if (advice != null)
            foreach (var a in advice)
            {
                var d = a as Dictionary<string, object>;
                string fit = Get(d, "fit");
                Color c = fit == "fits" ? Green : fit == "tight" ? Gold : Red;
                Add((fit == "fits" ? "\u2713 " : fit == "tight" ? "~ " : "\u2717 ") + Get(d, "area") + ":  ", c, true);
                Add(Get(d, "advice") + "\n", Ink, false);
            }
        Add("\nModels aren't changed here: get them with Get models, then pick them in the model boxes.", Dim, false);
        var changes = m.ContainsKey("changes") ? m["changes"] as System.Collections.ArrayList : null;
        if (changes == null || changes.Count == 0)
            question.Text = "Your settings already match this advice. Nothing to change.";
        else
        {
            var lines = new List<string>();
            foreach (var c in changes) lines.Add(Convert.ToString(c));
            question.Text = "Apply these settings?\n    " + string.Join("\n    ", lines.ToArray()) +
                "\nworker.json is backed up first (state\\backups). Firestarter then restarts its worker; a task that's running starts over.";
            yes.Visible = true;
            no.Text = "No";
        }
    }

    void Apply()
    {
        yes.Enabled = no.Enabled = false;
        ThreadPool.QueueUserWorkItem(_ =>
        {
            string o;
            try { o = FirestarterApp.Run("specs-apply"); } catch (Exception ex) { o = ex.Message; }
            try
            {
                BeginInvoke((Action)(() =>
                {
                    Dictionary<string, object> m = null;
                    try { m = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(o); } catch { }
                    Applied = m != null && m.ContainsKey("applied");
                    question.Text = Applied ? "Applied. worker.json was backed up in state\\backups." : "Not applied: " + o.Trim();
                    yes.Visible = false; no.Text = "Close"; no.Enabled = true;
                }));
            }
            catch { }
        });
    }
}
#endif

#if !SMITHY
// "ZOO items" window (Joomla): 1. add your ZOO app's CSV export once, 2. ask for new items
// (by voice or command line), 3. import the new-....csv file in ZOO yourself, then Mark
// imported keeps the app's list up to date. The steps match plain ZOO or Essentials for
// ZOO (Site setup). The work is done by zoo_csv.py through "worker.py zoo-...".
class ZooForm : Form
{
    static Color Bg { get { return Theme.Bg; } }
    static Color Ink { get { return Theme.Ink; } }
    static Color Dim { get { return Theme.Dim; } }
    static Color Ember { get { return Theme.Accent; } }
    static Color Gold { get { return Theme.Gold; } }
    static Color PurpleFill { get { return Theme.Fill; } }
    static Color PurpleLine { get { return Theme.Line; } }

    readonly Panel body = new Panel();
    readonly Label result = new Label();
    readonly List<Dictionary<string, object>> ready = new List<Dictionary<string, object>>();
    ListBox files;
    TextBox appName;

    public ZooForm()
    {
        Text = "Firestarter: ZOO items";
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false; MinimizeBox = false;
        StartPosition = FormStartPosition.CenterParent;
        ClientSize = new Size(560, 680);
        AutoAnchor.Fit(this, true);
        BackColor = Bg; ForeColor = Ink;
        Font = new Font("Segoe UI", 10f);
        body.SetBounds(0, 0, 560, 600);
        body.AutoScroll = true;
        Controls.Add(body);
        result.SetBounds(16, 604, 528, 36); result.ForeColor = Gold;
        Controls.Add(result);
        var close = new Button();
        Style(close, "Close", 444, 640, 100, false);
        close.Click += (s, e) => Close();
        LoadList();
    }

    void Style(Button b, string text, int x, int y, int w, bool inBody)
    {
        b.Text = text; b.SetBounds(x, y, w, 32);
        b.FlatStyle = FlatStyle.Flat;
        b.FlatAppearance.BorderColor = PurpleLine;
        b.BackColor = PurpleFill; b.ForeColor = Ink;
        if (inBody) body.Controls.Add(b); else Controls.Add(b);
    }

    Label AddLabel(string text, int x, int y, int w, Color c, bool bold = false, float size = 10f)
    {
        var l = new Label();
        l.Text = text; l.ForeColor = c;
        l.Font = new Font("Segoe UI", size, bold ? FontStyle.Bold : FontStyle.Regular);
        l.MaximumSize = new Size(w, 0); l.AutoSize = true;
        l.Location = new Point(x, y);
        body.Controls.Add(l);
        return l;
    }

    static string Get(Dictionary<string, object> s, string k)
    {
        return s != null && s.ContainsKey(k) && s[k] != null ? Convert.ToString(s[k]) : "";
    }

    void LoadList()
    {
        ThreadPool.QueueUserWorkItem(_ =>
        {
            Dictionary<string, object> m = null;
            try { m = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(FirestarterApp.Run("zoo-list")); } catch { }
            try { BeginInvoke((Action)(() => Fill(m))); } catch { }
        });
    }

    int Steps(System.Collections.ArrayList steps, int y)
    {
        int n = 1;
        foreach (var st in steps) y = AddLabel(n++ + ".  " + Convert.ToString(st), 24, y, 500, Ink).Bottom + 3;
        return y;
    }

    void Fill(Dictionary<string, object> m)
    {
        int keep = -body.AutoScrollPosition.Y;
        body.Controls.Clear();
        ready.Clear();
        if (m == null) { AddLabel("Couldn't read the ZOO list (try  worker.py zoo-list  in PowerShell).", 16, 16, 520, Gold); return; }
        var g = (Dictionary<string, object>)m["guide"];
        int y = 14;
        y = AddLabel("ZOO items", 16, y, 520, Ember, true, 13f).Bottom + 4;
        y = AddLabel("New ZOO items as a file you import yourself. Firestarter never logs in to your site.",
                     16, y, 520, Dim).Bottom + 8;
        if (Get(m, "zoo") != "True")
            y = AddLabel("ZOO isn't ticked in Site setup (Joomla). Tick it there so Firestarter knows.",
                         16, y, 520, Gold).Bottom + 8;

        // 1. the export, once per app
        y = AddLabel("1.  Add your ZOO app (once)", 16, y + 4, 520, Ink, true).Bottom + 4;
        y = Steps((System.Collections.ArrayList)g["export"], y);
        var link = new LinkLabel();
        link.Text = Get(g, "link_text"); link.LinkColor = Ember; link.AutoSize = true;
        link.Location = new Point(24, y + 2);
        string url = Get(g, "link");
        link.LinkClicked += (s, e) => { try { Process.Start(url); } catch { } };
        body.Controls.Add(link);
        y = link.Bottom + 8;
        AddLabel("App name", 24, y + 5, 90, Dim);
        appName = new TextBox();
        appName.SetBounds(110, y + 2, 200, 26);
        appName.BackColor = PurpleFill; appName.ForeColor = Ink; appName.BorderStyle = BorderStyle.FixedSingle;
        body.Controls.Add(appName);
        var choose = new Button();
        Style(choose, "Choose CSV…", 320, y, 150, true);
        choose.Click += (s, e) => AddExport();
        y += 40;
        var apps = (System.Collections.ArrayList)m["apps"];
        if (apps.Count == 0) y = AddLabel("No ZOO app added yet.", 24, y, 500, Dim).Bottom + 6;
        foreach (var o in apps)
        {
            var a = (Dictionary<string, object>)o;
            y = AddLabel(Get(a, "name") + ": " + Get(a, "items") + " items, " + Get(a, "columns") + " columns (added " +
                         Get(a, "added") + ")", 24, y, 500, Ink).Bottom + 3;
        }

        // 2. asking for items
        y = AddLabel("2.  Ask for new items", 16, y + 10, 520, Ink, true).Bottom + 4;
        y = AddLabel("Say: “Firestarter, add ZOO items: three yarn bowls, oak, maple and cherry”. " +
                     "It writes them as a file with your app's columns. (Command line: worker.py add zoo BRIEF.)",
                     24, y, 500, Dim).Bottom + 6;

        // 3. importing them
        y = AddLabel("3.  Import them in ZOO", 16, y + 10, 520, Ink, true).Bottom + 4;
        y = Steps((System.Collections.ArrayList)g["import"], y);
        y = AddLabel(Get(g, "note"), 24, y + 2, 500, Dim).Bottom + 8;
        files = new ListBox();
        files.SetBounds(24, y, 500, 96);
        files.BackColor = PurpleFill; files.ForeColor = Ink; files.BorderStyle = BorderStyle.FixedSingle;
        body.Controls.Add(files);
        foreach (var o in (System.Collections.ArrayList)m["ready"])
        {
            var r = (Dictionary<string, object>)o;
            ready.Add(r);
            files.Items.Add("Task " + Get(r, "id") + ": " + Get(r, "items") + " new items for " + Get(r, "app") +
                            (Get(r, "imported") == "True" ? "   [imported]" : ""));
        }
        if (ready.Count == 0) files.Items.Add("No new item files yet.");
        else files.SelectedIndex = 0;
        y = files.Bottom + 6;
        var show = new Button();
        Style(show, "Show file", 24, y, 150, true);
        show.Click += (s, e) => ShowFile();
        var mark = new Button();
        Style(mark, "Mark imported", 184, y, 170, true);
        mark.Click += (s, e) => MarkImported();
        var pad = new Label(); pad.SetBounds(16, y + 40, 10, 10); body.Controls.Add(pad);
        body.AutoScrollPosition = new Point(0, keep);
    }

    Dictionary<string, object> Current()
    {
        int i = files == null ? -1 : files.SelectedIndex;
        return i >= 0 && i < ready.Count ? ready[i] : null;
    }

    void AddExport()
    {
        string name = (appName.Text ?? "").Replace("\"", "").Trim();
        if (name == "") { result.Text = "Type the app's name first (for example Products)."; return; }
        using (var d = new OpenFileDialog())
        {
            d.Title = "Your ZOO CSV export";
            d.Filter = "CSV files (*.csv)|*.csv|All files (*.*)|*.*";
            if (d.ShowDialog(this) != DialogResult.OK) return;
            string file = d.FileName;
            result.ForeColor = Gold; result.Text = "Adding…";
            Run("zoo-add \"" + name + "\" \"" + file + "\"");
        }
    }

    void ShowFile()
    {
        var r = Current();
        if (r == null) return;
        try { Process.Start("explorer.exe", "/select,\"" + Get(r, "file") + "\""); } catch { }
    }

    void MarkImported()
    {
        var r = Current();
        if (r == null) return;
        if (Get(r, "imported") == "True") { result.Text = "That file is already marked imported."; return; }
        var ok = ThemedBox.Show(this, "Did you import task " + Get(r, "id") + "'s file in ZOO?\n\nThis adds its " +
                                 Get(r, "items") + " items to your " + Get(r, "app") + " list. It changes nothing on your site.",
                                 "Mark imported", MessageBoxButtons.YesNo, MessageBoxIcon.Question, MessageBoxDefaultButton.Button2);
        if (ok != DialogResult.Yes) return;
        Run("zoo-imported " + Get(r, "id"));
    }

    void Run(string args)
    {
        ThreadPool.QueueUserWorkItem(_ =>
        {
            string o = "";
            try { o = FirestarterApp.Run(args).Trim(); } catch (Exception ex) { o = ex.Message; }
            if (o == "") o = "Something went wrong (try  worker.py " + args + "  in PowerShell).";
            try { BeginInvoke((Action)(() => {
                result.ForeColor = o.StartsWith("Not") || o.StartsWith("Something") ? Gold : Ember;
                result.Text = o;
                LoadList();
            })); } catch { }
        });
    }
}
#endif
