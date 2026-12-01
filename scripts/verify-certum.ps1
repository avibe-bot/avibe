# Verify a signed release PE without running it. Shared by the inner and outer jobs.
[CmdletBinding()]
param([Parameter(Mandatory)][string]$Path)

$ErrorActionPreference = 'Stop'
$signature = Get-AuthenticodeSignature -LiteralPath $Path
if ($signature.Status -ne 'Valid' -or $signature.SignatureType -ne 'Authenticode') {
    throw 'Certum Authenticode verification failed'
}
$certificate = $signature.SignerCertificate
if ($certificate.GetNameInfo('SimpleName', $false) -ne 'YUHAO CHEN') { throw 'Unexpected Authenticode publisher' }
if ($certificate.GetNameInfo('SimpleName', $true) -ne 'Certum Code Signing 2021 CA') { throw 'Unexpected Authenticode issuer' }
$codeSigningEku = @($certificate.Extensions |
    Where-Object { $_.Oid.Value -eq '2.5.29.37' } |
    ForEach-Object { $_.EnhancedKeyUsages } |
    Where-Object { $_.Value -eq '1.3.6.1.5.5.7.3.3' })
if ($codeSigningEku.Count -eq 0) { throw 'Signer certificate is missing the code-signing EKU' }
if ($certificate.NotAfter.ToUniversalTime().ToString('yyyy-MM-dd') -ne '2027-11-05') { throw 'Unexpected Certum certificate expiry' }
if ($null -eq $signature.TimeStamperCertificate) { throw 'Missing Authenticode timestamp' }
if ($signature.TimeStamperCertificate.Issuer -notmatch 'Certum') { throw 'Unexpected timestamp issuer' }

$tampered = Join-Path ([IO.Path]::GetTempPath()) ("certum-tampered-{0}.exe" -f [guid]::NewGuid())
try {
    Copy-Item -LiteralPath $Path -Destination $tampered
    $stream = [IO.File]::Open($tampered, 'Open', 'ReadWrite', 'None')
    try {
        $stream.Position = 4096
        $byte = $stream.ReadByte()
        if ($byte -lt 0) { throw 'Signed PE is unexpectedly short' }
        $stream.Position = 4096
        $stream.WriteByte($byte -bxor 1)
    } finally { $stream.Dispose() }
    $negative = Get-AuthenticodeSignature -LiteralPath $tampered
    if ($negative.Status -eq 'Valid') { throw 'Tampered PE still verified' }
} finally {
    if (Test-Path -LiteralPath $tampered) { Remove-Item -LiteralPath $tampered -Force }
}
