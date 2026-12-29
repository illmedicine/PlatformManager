<#
.SYNOPSIS
  Reads the text in one image with the OCR built into Windows (Windows.Media.Ocr). Run by Platform Manager (tools\ppm_ocr.py) under Windows PowerShell 5.1; nothing leaves this PC.
.OUTPUT
  One line of JSON: {"ok":true,"text":"...","lines":N,"language":"en-US"} or {"ok":false,"error":"..."}.
#>
param([Parameter(Mandatory = $true)][string]$Path)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)

function Done($o) { [Console]::Out.WriteLine(($o | ConvertTo-Json -Compress -Depth 4)); exit 0 }

try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    [void][Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
    [void][Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType = WindowsRuntime]
    [void][Windows.Graphics.Imaging.BitmapTransform, Windows.Foundation, ContentType = WindowsRuntime]
    [void][Windows.Storage.StorageFile, Windows.Foundation, ContentType = WindowsRuntime]

    $asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
            $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
    function Await($op, [Type]$type) {
        $t = $asTask.MakeGenericMethod($type).Invoke($null, @($op))
        [void]$t.Wait(-1)
        $t.Result
    }

    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
    if (-not $engine) { Done @{ ok = $false; error = 'Windows has no OCR language installed for this account.' } }

    $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($Path)) ([Windows.Storage.StorageFile])
    $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])

    # The engine reads small print poorly and refuses very large pictures: aim for 1600 to 4000 pixels on the long side.
    $w = [double]$decoder.PixelWidth; $h = [double]$decoder.PixelHeight
    $long = [Math]::Max($w, $h)
    $limit = [Math]::Min([double][Windows.Media.Ocr.OcrEngine]::MaxImageDimension, 4000)
    $scale = 1.0
    if ($long -lt 1600) { $scale = 1600 / $long } elseif ($long -gt $limit) { $scale = $limit / $long }
    $tf = New-Object Windows.Graphics.Imaging.BitmapTransform
    $tf.ScaledWidth = [uint32][Math]::Max(1, [Math]::Round($w * $scale))
    $tf.ScaledHeight = [uint32][Math]::Max(1, [Math]::Round($h * $scale))
    $tf.InterpolationMode = [Windows.Graphics.Imaging.BitmapInterpolationMode]::Fant

    $bmp = Await ($decoder.GetSoftwareBitmapAsync([Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8, [Windows.Graphics.Imaging.BitmapAlphaMode]::Premultiplied, $tf,
            [Windows.Graphics.Imaging.ExifOrientationMode]::RespectExifOrientation, [Windows.Graphics.Imaging.ColorManagementMode]::DoNotColorManage)) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $res = Await ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])

    $lines = @($res.Lines | ForEach-Object { $_.Text })
    Done @{ ok = $true; text = ($lines -join "`n"); lines = $lines.Count; language = $engine.RecognizerLanguage.LanguageTag }
}
catch {
    Done @{ ok = $false; error = $_.Exception.Message }
}
