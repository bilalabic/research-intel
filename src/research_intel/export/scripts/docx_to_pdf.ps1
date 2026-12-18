<#
.SYNOPSIS
  Converts a DOCX file to PDF/A-1 via single-pass Microsoft Word COM after updating safe fields.
.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File docx_to_pdf.ps1 -Docx report.docx
  powershell -NoProfile -ExecutionPolicy Bypass -File docx_to_pdf.ps1 -Docx report.docx -Pdf report.pdf
.NOTES
  The source DOCX is opened read-only with macros disabled (AutomationSecurity=3) and closed without saving.
  Only safe numbering/TOC fields (SEQ, TOC, NUMPAGES, PAGE) are updated; external link/DDE fields are never evaluated.
  If Microsoft Word is unavailable, research_intel.export.pdf_render falls back to LibreOffice.
#>
param(
    [Parameter(Mandatory = $true)][string]$Docx,
    [string]$Pdf
)
$ErrorActionPreference = 'Stop'
$docxPath = (Resolve-Path -LiteralPath $Docx).Path
if (-not $Pdf) { $Pdf = [IO.Path]::ChangeExtension($docxPath, '.pdf') }
$pdfPath = [IO.Path]::GetFullPath($Pdf)

$word = $null
$doc = $null
try {
    $word = New-Object -ComObject Word.Application
    $word.Visible = $false
    $word.DisplayAlerts = 0
    $word.AutomationSecurity = 3   # msoAutomationSecurityForceDisable (blocks macros/auto-open)
    $doc = $word.Documents.Open($docxPath, $false, $true)   # ConfirmConversions=false, ReadOnly=true
    # Update ONLY safe numbering/TOC fields (12=SEQ, 13=TOC, 26=NUMPAGES, 33=PAGE);
    # never evaluate INCLUDETEXT, INCLUDEPICTURE, LINK, DATABASE, or DDE fields.
    $safeFieldTypes = @(12, 13, 26, 33)
    foreach ($fld in $doc.Fields) {
        if ($safeFieldTypes -contains [int]$fld.Type) {
            [void]$fld.Update()
        }
    }
    foreach ($toc in $doc.TablesOfContents) { [void]$toc.Update() }
    # Field/TOC updates can change pagination; force Repaginate before PDF export.
    $doc.Repaginate()
    # 17=PDF, OpenAfter=no, OptimizeFor=print(0), Range=all(0), From/To, Item=content(0),
    # IncludeDocProps, KeepIRM, CreateBookmarks=headings(1), DocStructureTags, BitmapMissingFonts,
    # UseISO19005_1 (PDF/A-1: embeds all fonts)
    $doc.ExportAsFixedFormat($pdfPath, 17, $false, 0, 0, 1, 1, 0, $true, $true, 1, $true, $true, $true)
}
finally {
    if ($null -ne $doc) {
        try { $doc.Close([ref]0) } catch { }                # 0 = wdDoNotSaveChanges
        [void][Runtime.InteropServices.Marshal]::ReleaseComObject($doc)
    }
    if ($null -ne $word) {
        try { $word.Quit() } catch { }
        [void][Runtime.InteropServices.Marshal]::ReleaseComObject($word)
    }
}
Write-Output "PDF: $pdfPath"
