// OwnerPin.cs: the owner PIN box and "Set owner PIN..." for the Othos window (C# 5, compiled with Othos.cs and
// WindowFit.cs by build-othos-app.ps1). Plan: Othos_future\code\Installer plan 2026-11-23 - Othos window PIN box.md.
// Othos's own ownerpin.py does all the checking and storing; this file only asks for the PIN and hands it over on
// ownerpin.py's stdin (never on a command line, which other programs can see). The PIN is never saved, logged or
// shown, and each box is emptied as soon as the PIN is sent. Nothing here uses the network.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;

static class OwnerPin
{
    // the Othos folder (set by the Othos window; a test points it at a throwaway copy)
    internal static string AgentDir = "";

    // the Othos window's own colours (Othos.cs, MainForm)
    static readonly Color Bg = Color.FromArgb(2, 7, 5);
    static readonly Color Ink = Color.FromArgb(200, 230, 210);
    static readonly Color Dim = Color.FromArgb(140, 162, 150);
    static readonly Color Green = Color.FromArgb(61, 220, 132);
    static readonly Color Gold = Color.FromArgb(231, 195, 104);
    static readonly Color Field = Color.FromArgb(5, 12, 8);
    static readonly Color PurpleFill = Color.FromArgb(14, 16, 25);
    static readonly Color PurpleHover = Color.FromArgb(25, 24, 43);
    static readonly Color PurpleLine = Color.FromArgb(64, 53, 105);

    static string StateDir { get { return Path.Combine(AgentDir, "state"); } }

    // a PIN is set: only whether the file is there, never what's in it
    internal static bool HasPin() { return File.Exists(Path.Combine(StateDir, "owner-pin.json")); }

    // what a test sees of each run: the arguments only (the PIN never is one)
    internal static readonly List<string> ArgsSent = new List<string>();

    internal static int TimeoutMs = 30000;   // a test makes it short

    // Runs ownerpin.py with these arguments, writing `stdin` to it (the PIN lines). Returns what it printed.
    // The PIN goes as UTF-8 bytes whatever the PC's own encoding is, and "utf-8-sig" makes Python drop the marker (BOM)
    // that Windows puts in front of it when the console is UTF-8; without both, the PIN that arrives isn't the one typed.
    internal static string Run(string args, string stdin, out int exitCode)
    {
        exitCode = -1;
        string script = Path.Combine(AgentDir, "ownerpin.py");
        string py = Path.Combine(Path.Combine(Path.Combine(AgentDir, ".venv"), "Scripts"), "python.exe");
        if (!File.Exists(script) || !File.Exists(py)) return "Othos's PIN program wasn't found.";
        lock (ArgsSent) ArgsSent.Add(args);
        try
        {
            var psi = new ProcessStartInfo(py, "\"" + script + "\" " + args);
            psi.WorkingDirectory = AgentDir;
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            psi.RedirectStandardInput = true;
            psi.RedirectStandardOutput = true;
            psi.RedirectStandardError = true;
            psi.StandardOutputEncoding = System.Text.Encoding.UTF8;
            psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8-sig";
            using (var p = Process.Start(psi))
            {
                var o = new System.Text.StringBuilder();
                p.OutputDataReceived += delegate(object s, DataReceivedEventArgs e) { if (e.Data != null) lock (o) o.AppendLine(e.Data); };
                p.BeginOutputReadLine();
                p.BeginErrorReadLine();   // emptied and thrown away
                if (stdin != null)
                {
                    byte[] bytes = new System.Text.UTF8Encoding(false).GetBytes(stdin);
                    p.StandardInput.BaseStream.Write(bytes, 0, bytes.Length);
                    p.StandardInput.BaseStream.Flush();
                    Array.Clear(bytes, 0, bytes.Length);
                }
                p.StandardInput.Close();
                if (!p.WaitForExit(TimeoutMs))
                {
                    try { p.Kill(); } catch { }
                    return "Othos's PIN program took too long to answer.";
                }
                p.WaitForExit();   // the last of what it printed
                exitCode = p.ExitCode;
                lock (o) return o.ToString().Trim('\ufeff', ' ', '\r', '\n');
            }
        }
        catch (Exception ex) { return "Couldn't run the PIN program: " + ex.Message; }
    }

    // ---- watching for requests (called from the Othos window's 3-second refresh)
    static DateTime lastStamp = DateTime.MinValue;
    static int busy;
    static readonly HashSet<string> seen = new HashSet<string>();
    internal static int PendingRuns;   // how many times "pending" ran (a test checks it stays light)

    internal class Request { public string Id, Words; public int SecondsLeft; }

    internal static List<Request> ParsePending(string json)
    {
        var list = new List<Request>();
        foreach (Match m in Regex.Matches(json ?? "", "\\{[^{}]*\\}"))
        {
            Match id = Regex.Match(m.Value, "\"id\"\\s*:\\s*\"([0-9a-f]+)\"");
            Match w = Regex.Match(m.Value, "\"words\"\\s*:\\s*\"((?:[^\"\\\\]|\\\\.)*)\"");
            Match s = Regex.Match(m.Value, "\"seconds_left\"\\s*:\\s*(-?\\d+)");
            if (!id.Success) continue;
            var r = new Request();
            r.Id = id.Groups[1].Value;
            try { r.Words = w.Success ? Regex.Unescape(w.Groups[1].Value) : "do that"; } catch { r.Words = "do that"; }
            r.SecondsLeft = s.Success ? int.Parse(s.Groups[1].Value) : 0;
            if (r.SecondsLeft > 0) list.Add(r);
        }
        return list;
    }

    // Light on the CPU: only the date of state\owner-approvals.json is looked at; ownerpin.py runs only when that
    // changes and a PIN is set, off the window's thread. Unseen requests then get the PIN box, one after another.
    internal static void Poll(Form owner)
    {
        if (AgentDir.Length == 0 || !HasPin()) return;
        string f = Path.Combine(StateDir, "owner-approvals.json");
        DateTime stamp;
        try { if (!File.Exists(f)) return; stamp = File.GetLastWriteTimeUtc(f); } catch { return; }
        if (stamp == lastStamp || Interlocked.CompareExchange(ref busy, 1, 0) != 0) return;
        lastStamp = stamp;
        ThreadPool.QueueUserWorkItem(delegate
        {
            List<Request> fresh = new List<Request>();
            try
            {
                int code;
                PendingRuns++;
                foreach (Request r in ParsePending(Run("pending", null, out code)))
                    if (seen.Add(r.Id)) fresh.Add(r);
            }
            catch { }
            if (fresh.Count == 0 || owner.IsDisposed) { busy = 0; return; }
            try
            {
                owner.BeginInvoke((Action)delegate
                {
                    try { foreach (Request r in fresh) ShowApprove(owner, r); }
                    finally { busy = 0; }
                });
            }
            catch { busy = 0; }
        });
    }

    // ---- the boxes
    static Form NewBox(Form owner, Size open)
    {
        var d = new Form();
        d.Text = "Owner PIN";
        if (owner != null) d.Icon = owner.Icon;
        d.StartPosition = owner == null ? FormStartPosition.CenterScreen : FormStartPosition.CenterParent;
        d.ShowInTaskbar = owner == null || !owner.Visible;
        d.BackColor = Bg;
        d.ForeColor = Ink;
        d.Font = new Font("Segoe UI", 10f);
        d.ClientSize = open;   // set before the controls are added: Anchor remembers each one's distance to the edges
        var h = new Label();
        h.Text = "O W N E R   P I N";
        h.Font = new Font("Segoe UI Semibold", 14f);
        h.ForeColor = Green;
        h.SetBounds(20, 14, open.Width - 40, 30);
        h.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
        d.Controls.Add(h);
        return d;
    }

    static Label AddText(Form d, string text, int y, int height, Color color)
    {
        var t = new Label();
        t.Text = text;
        t.ForeColor = color;
        t.SetBounds(22, y, d.ClientSize.Width - 44, height);
        t.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
        d.Controls.Add(t);
        return t;
    }

    static TextBox AddPinField(Form d, string label, int y)
    {
        AddText(d, label, y, 22, Dim);
        var b = new TextBox();
        b.UseSystemPasswordChar = true;
        b.BackColor = Field;
        b.ForeColor = Ink;
        b.BorderStyle = BorderStyle.FixedSingle;
        b.SetBounds(22, y + 24, d.ClientSize.Width - 44, 26);
        b.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
        d.Controls.Add(b);
        return b;
    }

    // "Show password": off each time the box opens; ticked, the boxes show what's typed.
    static CheckBox AddShow(Form d, int y, params TextBox[] fields)
    {
        var c = new CheckBox();
        c.Name = "show";
        c.Text = "Show password";
        c.AutoSize = true;
        c.ForeColor = Ink;
        c.BackColor = Bg;
        c.Location = new Point(22, y);
        c.CheckedChanged += delegate
        {
            foreach (TextBox f in fields) if (f != null) f.UseSystemPasswordChar = !c.Checked;
        };
        d.Controls.Add(c);
        return c;
    }

    static Button AddButton(Form d, string text, int x, bool main)
    {
        var b = new Button();
        b.Text = text;
        b.SetBounds(x, d.ClientSize.Height - 54, 150, 36);
        b.Anchor = AnchorStyles.Bottom | AnchorStyles.Left;
        b.FlatStyle = FlatStyle.Flat;
        b.FlatAppearance.BorderColor = main ? Green : PurpleLine;
        b.FlatAppearance.MouseOverBackColor = PurpleHover;
        b.FlatAppearance.MouseDownBackColor = PurpleHover;
        b.BackColor = PurpleFill;
        b.ForeColor = Ink;
        d.Controls.Add(b);
        return b;
    }

    static string Wait(int seconds)
    {
        if (seconds <= 0) return "time's up";
        int m = seconds / 60, s = seconds % 60;
        return (m > 0 ? m + (m == 1 ? " minute " : " minutes ") : "") + s + (s == 1 ? " second" : " seconds") + " left";
    }

    // What ownerpin.py's approve printed, as the box's answer: "approved", "retry" (a wrong PIN) or "stop".
    internal static string ApproveVerdict(string said)
    {
        if (said.StartsWith("Approved")) return "approved";
        if (said.StartsWith("That PIN isn't right")) return "retry";
        return "stop";
    }

    // Built apart from showing it, so a test can look at it off screen.
    internal static Form BuildApprove(Form owner, Request r)
    {
        Form d = NewBox(owner, new Size(484, 250));
        d.TopMost = true;   // over the call page: the owner just asked for this
        Label what = AddText(d, OwnerPinText.Asked(r.Words), 54, 44, Ink);
        what.Name = "what";
        TextBox pin = AddPinField(d, "Owner PIN", 100);
        pin.Name = "pin";
        Label note = AddText(d, Wait(r.SecondsLeft), 154, 24, Dim);
        note.Name = "note";
        Button allow = AddButton(d, "Allow", 22, true);
        Button no = AddButton(d, "Don't allow", 182, false);
        no.DialogResult = DialogResult.Cancel;
        d.AcceptButton = allow;   // Enter = Allow only
        d.CancelButton = no;      // Escape = Don't allow; X and Alt+F4 close it with nothing allowed
        DateTime ends = DateTime.UtcNow.AddSeconds(r.SecondsLeft);
        var tick = new System.Windows.Forms.Timer();
        tick.Interval = 1000;
        bool done = false;
        tick.Tick += delegate
        {
            int left = (int)Math.Ceiling((ends - DateTime.UtcNow).TotalSeconds);
            if (done) return;
            if (left <= 0) { tick.Stop(); d.Close(); return; }
            note.Text = Wait(left);
        };
        allow.Click += delegate
        {
            if (done || pin.Text.Length == 0) return;
            allow.Enabled = false;
            d.Cursor = Cursors.WaitCursor;
            int code;
            string said = Run("approve " + r.Id, pin.Text + "\n", out code);
            pin.Text = "";
            d.Cursor = Cursors.Default;
            string v = ApproveVerdict(said);
            note.Text = said;
            note.ForeColor = v == "approved" ? Green : Gold;
            if (v == "approved") { done = true; tick.Stop(); d.DialogResult = DialogResult.OK; }
            else if (v == "retry") { allow.Enabled = true; pin.Focus(); }
            else { done = true; tick.Stop(); no.Text = "Close"; }
        };
        d.FormClosed += delegate { tick.Stop(); tick.Dispose(); pin.Text = ""; };
        d.Shown += delegate { tick.Start(); d.Activate(); pin.Focus(); };
        WindowFit.ApplyDialog(d, d.ClientSize);
        return d;
    }

    static void ShowApprove(Form owner, Request r)
    {
        using (Form d = BuildApprove(owner, r)) d.ShowDialog(owner);
    }

    // "Set owner PIN..." from the Othos window.
    internal static Form BuildSet(Form owner)
    {
        bool has = HasPin();
        int top = 112;   // just below the three lines of OwnerPinText.Why
        Form d = NewBox(owner, new Size(484, (has ? 408 : 354)));
        AddText(d, OwnerPinText.Why, 50, 58, Ink);
        TextBox cur = null;
        if (has) { cur = AddPinField(d, "Current PIN", top); cur.Name = "current"; top += 54; }
        TextBox n1 = AddPinField(d, "New PIN", top); n1.Name = "new";
        TextBox n2 = AddPinField(d, "Type it again", top + 54); n2.Name = "again";
        AddShow(d, top + 110, cur, n1, n2);
        Label note = AddText(d, OwnerPinText.Forgot, top + 138, 40, Dim);
        note.Name = "note";
        Button save = AddButton(d, "Save", 22, true);
        Button cancel = AddButton(d, "Cancel", 182, false);
        cancel.DialogResult = DialogResult.Cancel;
        d.AcceptButton = save;
        d.CancelButton = cancel;
        save.Click += delegate
        {
            string why = OwnerPinText.Check(cur == null ? null : cur.Text, n1.Text, n2.Text);
            if (why != null) { note.Text = why; note.ForeColor = Gold; return; }
            save.Enabled = false;
            d.Cursor = Cursors.WaitCursor;
            int code;
            string said = Run("set", (cur == null ? "" : cur.Text + "\n") + n1.Text + "\n", out code);
            if (cur != null) cur.Text = "";
            n1.Text = ""; n2.Text = "";
            d.Cursor = Cursors.Default;
            note.Text = code == 0 ? "Owner PIN set. Othos will ask for it before starting tasks or switching to code chat."
                                  : said;
            note.ForeColor = code == 0 ? Green : Gold;
            if (code == 0) cancel.Text = "Close";
            else save.Enabled = true;
        };
        d.FormClosed += delegate { if (cur != null) cur.Text = ""; n1.Text = ""; n2.Text = ""; };
        WindowFit.ApplyDialog(d, d.ClientSize);
        return d;
    }

    internal static void ShowSet(Form owner)
    {
        using (Form d = BuildSet(owner)) d.ShowDialog(owner);
    }
}

// The words the boxes say, and the check before anything is sent (kept apart so a test can read them).
static class OwnerPinText
{
    internal const string Why =
        "With a PIN, starting tasks or switching to code chat by voice needs the PIN typed here, never said out loud, " +
        "because Othos can't tell voices apart. 4 to 12 digits, or a passphrase of 6 or more characters.";
    internal const string Forgot =
        "Forgot it? Delete state\\owner-pin.json in the Othos folder, then set a new one.";

    internal static string Asked(string words)
    {
        return "Othos was asked to " + words + ". Type the owner PIN to allow it.";
    }

    // null when it may be sent; otherwise what to say. ownerpin.py still judges the PIN itself.
    internal static string Check(string current, string pin, string again)
    {
        if (current != null && current.Length == 0) return "Type the current PIN first.";
        if (pin.Length == 0) return "Type the new PIN.";
        if (pin != again) return "The two new PINs don't match. Nothing was changed.";
        if (pin.IndexOf('\n') >= 0 || pin.IndexOf('\r') >= 0) return "A PIN can't have a line break in it.";
        return null;
    }
}
