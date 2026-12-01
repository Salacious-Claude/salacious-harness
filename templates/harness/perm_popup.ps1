param([Parameter(Mandatory)][string]$Payload)
try {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing

    $data = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($Payload)) | ConvertFrom-Json
    $toolName = [string]$data.tool
    $detail = [string]$data.detail
    $label = [string]$data.label
    $foreverOk = [bool]$data.forever_ok
    $timeoutSec = [int]$data.timeout

    $script:result = ''

    $bg = [System.Drawing.Color]::FromArgb(25, 32, 42)
    $fg = [System.Drawing.Color]::FromArgb(238, 238, 238)
    $dim = [System.Drawing.Color]::FromArgb(150, 160, 175)
    $edge = [System.Drawing.Color]::FromArgb(70, 80, 95)
    $boxBg = [System.Drawing.Color]::FromArgb(16, 21, 28)
    $btnBg = [System.Drawing.Color]::FromArgb(40, 48, 60)
    $accent = [System.Drawing.Color]::FromArgb(64, 140, 255)
    $ui = New-Object System.Drawing.Font('Segoe UI', 10)

    $form = New-Object System.Windows.Forms.Form
    $form.Text = 'Claude Code permission'
    $form.TopMost = $true
    $form.StartPosition = 'CenterScreen'
    $form.FormBorderStyle = 'None'
    $form.ShowInTaskbar = $true
    $form.BackColor = $bg
    $form.ForeColor = $fg
    $form.Font = $ui
    $form.ClientSize = New-Object System.Drawing.Size(600, 400)
    $form.Add_Shown({ $form.Activate() })
    $form.Add_Paint({
        param($s, $e)
        $pen = New-Object System.Drawing.Pen($edge, 1)
        $e.Graphics.DrawRectangle($pen, 0, 0, $form.ClientSize.Width - 1, $form.ClientSize.Height - 1)
        $pen.Dispose()
    })

    # Windows 11 rounded corners; ignored where DWM does not support it.
    try {
        Add-Type -Namespace HxPerm -Name Dwm -MemberDefinition '[DllImport("dwmapi.dll")] public static extern int DwmSetWindowAttribute(IntPtr h, int a, ref int v, int s);'
        $form.Add_HandleCreated({ $v = 2; [void][HxPerm.Dwm]::DwmSetWindowAttribute($form.Handle, 33, [ref]$v, 4) })
    } catch {}

    # Drag the borderless window by any non-control area.
    $script:drag = $null
    $dragDown = { param($s, $e) if ($e.Button -eq 'Left') { $script:drag = $e.Location } }
    $dragMove = { param($s, $e) if ($script:drag) { $form.Location = New-Object System.Drawing.Point(($form.Left + $e.X - $script:drag.X), ($form.Top + $e.Y - $script:drag.Y)) } }
    $dragUp = { $script:drag = $null }
    $form.Add_MouseDown($dragDown); $form.Add_MouseMove($dragMove); $form.Add_MouseUp($dragUp)

    $title = New-Object System.Windows.Forms.Label
    $title.Text = 'Claude wants to use ' + $toolName
    $title.Font = New-Object System.Drawing.Font('Segoe UI Semibold', 14)
    $title.ForeColor = $fg
    $title.UseMnemonic = $false
    $title.Location = New-Object System.Drawing.Point(24, 18)
    $title.Size = New-Object System.Drawing.Size(552, 32)
    $title.Add_MouseDown($dragDown); $title.Add_MouseMove($dragMove); $title.Add_MouseUp($dragUp)
    $form.Controls.Add($title)

    $toolLabel = New-Object System.Windows.Forms.Label
    $toolLabel.Text = 'Claude Code permission request'
    $toolLabel.ForeColor = $dim
    $toolLabel.Location = New-Object System.Drawing.Point(24, 50)
    $toolLabel.Size = New-Object System.Drawing.Size(552, 20)
    $toolLabel.Add_MouseDown($dragDown); $toolLabel.Add_MouseMove($dragMove); $toolLabel.Add_MouseUp($dragUp)
    $form.Controls.Add($toolLabel)

    $detailBox = New-Object System.Windows.Forms.TextBox
    $detailBox.ReadOnly = $true
    $detailBox.Multiline = $true
    $detailBox.WordWrap = $true
    $detailBox.ScrollBars = 'Vertical'
    $detailBox.BorderStyle = 'FixedSingle'
    $detailBox.BackColor = $boxBg
    $detailBox.ForeColor = $fg
    $detailBox.Font = New-Object System.Drawing.Font('Consolas', 10)
    $detailBox.Text = $detail
    $detailBox.TabStop = $false
    $detailBox.Location = New-Object System.Drawing.Point(24, 82)
    $detailBox.Size = New-Object System.Drawing.Size(552, 170)
    $form.Controls.Add($detailBox)

    $ruleLabel = New-Object System.Windows.Forms.Label
    if ($foreverOk) {
        $ruleLabel.Text = 'Rule if approved forever: ' + $label
    } else {
        $ruleLabel.Text = 'Approve forever is off for this call (secret or harness path).'
    }
    $ruleLabel.ForeColor = $dim
    $ruleLabel.AutoEllipsis = $true
    $ruleLabel.UseMnemonic = $false
    $ruleLabel.Location = New-Object System.Drawing.Point(24, 262)
    $ruleLabel.Size = New-Object System.Drawing.Size(552, 60)
    $form.Controls.Add($ruleLabel)

    function New-HxButton($text, $x, $back, $border) {
        $b = New-Object System.Windows.Forms.Button
        $b.Text = $text
        $b.FlatStyle = 'Flat'
        $b.FlatAppearance.BorderColor = $border
        $b.FlatAppearance.BorderSize = 1
        $b.BackColor = $back
        $b.ForeColor = [System.Drawing.Color]::White
        $b.Cursor = [System.Windows.Forms.Cursors]::Hand
        $b.Location = New-Object System.Drawing.Point($x, 340)
        $b.Size = New-Object System.Drawing.Size(170, 38)
        $form.Controls.Add($b)
        return $b
    }

    $btnForever = New-HxButton 'Approve forever' 24 $btnBg $edge
    if (-not $foreverOk) { $btnForever.Enabled = $false; $btnForever.ForeColor = $dim }
    $btnForever.Add_Click({ $script:result = 'forever'; $form.Close() })

    $btnOnce = New-HxButton 'Approve once' 215 ([System.Drawing.Color]::FromArgb(30, 80, 160)) $accent
    $btnOnce.Add_Click({ $script:result = 'once'; $form.Close() })

    $btnDeny = New-HxButton "Don't approve" 406 ([System.Drawing.Color]::FromArgb(168, 47, 56)) ([System.Drawing.Color]::FromArgb(239, 103, 112))
    $btnDeny.Add_Click({ $script:result = 'deny'; $form.Close() })

    $form.CancelButton = $btnDeny

    $timer = New-Object System.Windows.Forms.Timer
    $timer.Interval = [Math]::Max(1, $timeoutSec) * 1000
    $timer.Add_Tick({ $timer.Stop(); $form.Close() })
    $timer.Start()

    [void]$form.ShowDialog()
    $timer.Stop()
    $timer.Dispose()
    $form.Dispose()

    if ($script:result -ne '') {
        [Console]::Out.WriteLine($script:result)
    }
    exit 0
} catch {
    exit 1
}
