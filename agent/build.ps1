# ============================================================================
# TrueSight - Build de l'agent Windows en exécutable .exe (PyInstaller)
# ----------------------------------------------------------------------------
# Produit le dossier onedir dist\truesight-agent\ (exe + _internal\) PUIS un
# paquet de déploiement dist\truesight-agent-<version>.zip (avec version.txt +
# empreinte SHA-256) à téléverser dans le dashboard (auto-update + lien d'install).
# L'exécutable embarque le service Windows, le compagnon ET le mode console.
#
# Prérequis :
#   - le « python » du PATH (Windows) — c'est LUI qui construit, donc c'est lui
#     qui doit porter les dépendances de l'agent (poste de build : 3.11)
#   - pip install -r requirements.txt   (inclut pyinstaller)
#
# Utilisation (depuis le dossier agent\) :
#   .\build.ps1
# ============================================================================

param(
    # Signature Authenticode (optionnelle) : empreinte d'un certificat du magasin,
    # ou chemin d'un .pfx. Sans cela, le binaire reste non signé (« éditeur
    # inconnu » à l'installation). Cf. make-signing-cert.ps1 et SIGNING.md.
    [string]$CertThumbprint,
    [string]$PfxPath,
    [System.Security.SecureString]$PfxPassword
)

# Arrête le script à la première erreur.
$ErrorActionPreference = "Stop"

# Se place dans le dossier du script (= dossier agent\).
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
Set-Location $scriptDir

Write-Host "=== Build de l'agent TrueSight ===" -ForegroundColor Cyan

# 1. Vérifie la présence de PyInstaller DANS L'INTERPRÉTEUR qui servira au build.
#    On ne cherche plus l'exécutable « pyinstaller » dans le PATH : il n'y figure
#    pas avec un Python du Microsoft Store (son dossier Scripts\ reste à l'écart),
#    et le build s'arrêtait là alors que tout était installé. Interroger le module
#    règle le problème et garantit surtout qu'on construit avec l'interpréteur qui
#    porte réellement les dépendances de l'agent.
Write-Host "Vérification de PyInstaller..." -ForegroundColor Yellow
$aPyInstaller = $false
try {
    python -c "import PyInstaller" 2>$null
    $aPyInstaller = ($LASTEXITCODE -eq 0)
} catch {
    $aPyInstaller = $false
}
if (-not $aPyInstaller) {
    Write-Host "PyInstaller introuvable. Installation des dépendances..." -ForegroundColor Yellow
    python -m pip install -r requirements.txt
}

# 1bis. pyzk 0.9 exactement (version figee, spec pointeuses 6.2 : c'est elle qui a lu
#       sans erreur les 70 000 pointages de la X628-C de Tana). Une autre version, ou
#       pyzk absent, ne part jamais dans le paquet : arret avant toute construction.
$pyzkVersion = ""
$pyzkLu = $false
try {
    $pyzkVersion = "$(python -c "import importlib.metadata as m; print(m.version('pyzk'))" 2>$null)".Trim()
    $pyzkLu = ($LASTEXITCODE -eq 0)
} catch {
    $pyzkLu = $false
}
if (-not $pyzkLu -or $pyzkVersion -ne "0.9") {
    Write-Host "=== Build interrompu : pyzk 0.9 requis (trouve : '$pyzkVersion') ===" -ForegroundColor Red
    Write-Host "    python -m pip install pyzk==0.9" -ForegroundColor Red
    exit 1
}
Write-Host "pyzk $pyzkVersion (version figee)" -ForegroundColor Green

# 2. Nettoie les artefacts d'un build précédent.
Write-Host "Nettoyage des builds précédents..." -ForegroundColor Yellow
foreach ($dir in @("build", "dist", "__pycache__")) {
    if (Test-Path $dir) {
        Remove-Item -Recurse -Force $dir -Confirm:$false
    }
}
if (Test-Path "truesight-agent.spec") {
    Remove-Item -Force "truesight-agent.spec" -Confirm:$false
}

# 3. Imports cachés nécessaires (modules chargés dynamiquement par pywin32/WMI).
#    win32timezone est requis par certains chemins de code pywin32.
$hiddenImports = @(
    "win32timezone",
    "win32serviceutil",
    "win32service",
    "win32event",
    "servicemanager",
    "win32crypt",
    "wmi",
    "win32com",
    "win32com.client",
    "pythoncom",
    "pywintypes",
    # --- Bureau à distance : capture, encodage, transport ---
    # Sans ces imports, l'exe ne pourrait pas capturer l'écran ni se connecter au relais.
    "mss",
    "mss.windows",
    "PIL",
    "PIL.Image",
    "websocket",
    # --- Terminal interactif : PTY ConPTY (pywinpty) ---
    # Sans cet import, l'exe ne pourrait pas lancer le shell PTY relayé.
    "winpty",
    # pywin32 pour le helper en session active (CreateProcessAsUser).
    "win32ts",
    "win32profile",
    "win32process",
    "win32security",
    "win32con",
    "win32api",
    # --- Compagnon de session utilisateur : IPC named pipe (service <-> compagnon) ---
    "win32pipe",
    "win32file",
    "winerror",
    # --- Presse-papiers partagé du bureau à distance (remote/clipboard.py) ---
    # Importé paresseusement dans une fonction : on le déclare explicitement pour
    # ne pas dépendre de l'analyse statique de PyInstaller (cf. incident winpty).
    "win32clipboard",
    # --- Encodage JPEG accéléré (optionnel) : PyTurboJPEG + numpy ---
    "turbojpeg",
    "numpy"
)

$hiddenArgs = @()
foreach ($imp in $hiddenImports) {
    $hiddenArgs += "--hidden-import"
    $hiddenArgs += $imp
}

# 3bis. DLL native libjpeg-turbo (turbojpeg.dll) — OPTIONNELLE.
#   Si présente sur le poste de build, on l'embarque (--add-binary) : l'agent
#   l'utilisera en priorité (encodage ~5-10x plus rapide que Pillow). Sinon le
#   build reste valide et l'agent se rabat automatiquement sur Pillow.
#   Localisation : variable TURBOJPEG_DLL, sinon installation standard.
$turbojpegArgs = @()
$turbojpegDll = $env:TURBOJPEG_DLL
if (-not $turbojpegDll -or -not (Test-Path $turbojpegDll)) {
    foreach ($cand in @("C:\libjpeg-turbo64\bin\turbojpeg.dll", "C:\libjpeg-turbo\bin\turbojpeg.dll")) {
        if (Test-Path $cand) { $turbojpegDll = $cand; break }
    }
}
if ($turbojpegDll -and (Test-Path $turbojpegDll)) {
    Write-Host "libjpeg-turbo detecte : $turbojpegDll (embarque)" -ForegroundColor Green
    $turbojpegArgs += "--add-binary"
    $turbojpegArgs += "$turbojpegDll;."
} else {
    Write-Host "turbojpeg.dll introuvable : encodage Pillow (repli). Definir TURBOJPEG_DLL pour l'accelerer." -ForegroundColor Yellow
}

# 3ter. Le WRAPPER Python (PyTurboJPEG) doit etre installe dans le venv, sinon la
#   DLL embarquee ci-dessus ne sert a RIEN : capture.py se rabat sur Pillow, en
#   silence. Cas vecu : livre pendant des semaines avec la DLL mais sans le module,
#   et personne ne l'a vu (une seule ligne INFO dans le journal du poste).
#   Ecart mesure sur un ecran 1080x1920 en q70 :
#     Pillow ....... 125 ms/trame, 211 Ko  -> plafond ~8 i/s
#     PyTurboJPEG ..   5 ms/trame,  81 Ko  -> plafond ~200 i/s
#   Soit 25x plus rapide ET 2,6x moins de donnees a pousser sur le reseau.
python -c "import turbojpeg" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host ""
    Write-Host "ATTENTION : PyTurboJPEG n'est PAS installe dans le venv de build." -ForegroundColor Red
    Write-Host "  L'agent produit encodera via Pillow : ~25x plus lent et ~2,6x plus" -ForegroundColor Red
    Write-Host "  volumineux. Corriger avant de livrer :" -ForegroundColor Red
    Write-Host "      .\.venv\Scripts\python.exe -m pip install -r requirements.txt" -ForegroundColor Red
    Write-Host ""
}

# 4. Lance PyInstaller en mode --onefile.
#    Le point d'entrée est __main__.py du paquet ; le service est inclus via
#    les hidden-imports + l'import de truesight_agent.service par le runner.
Write-Host "Compilation de l'exécutable (cela peut prendre un moment)..." -ForegroundColor Yellow

# Fichier d'amorçage : importe le paquet (import ABSOLU) et délègue selon le
# contexte (SCM => service ; sinon => console). On NE pointe PAS directement sur
# truesight_agent\__main__.py : exécuté en top-level, ses imports relatifs
# casseraient (« relative import with no known parent package »).
$entryPoint = Join-Path $scriptDir "run_agent.py"

# --exclude-module cv2 : dxcam propose un processeur d'image OpenCV, mais l'agent
# demande du BGRA BRUT (output_color="BGRA") — aucune conversion de couleur n'est
# donc jamais demandee, et dxcam charge cv2 paresseusement. Si OpenCV traine sur
# le poste de build, --collect-all dxcam l'embarque quand meme : 98 Mo pour rien,
# soit un paquet de 84 Mo au lieu de 37, a telecharger par tout le parc en
# auto-update. Les paquets en production (1.5.13 et avant) n'ont jamais contenu
# OpenCV et capturent tres bien ; verifie en plus en rendant cv2 introuvable
# (camera DXGI creee, trame 1920x1080 complete).
#
# --onedir (et NON --onefile) : produit un dossier dist\truesight-agent\ (exe +
# _internal\). Pas d'extraction temporaire au lancement → fiable quand le service
# SYSTEM relance le helper dans la session utilisateur via CreateProcessAsUser
# (l'extraction onefile échouait dans ce contexte → bureau à distance écran noir).
python -m PyInstaller `
    --onedir `
    --name "truesight-agent" `
    --console `
    --noconfirm `
    --paths "$scriptDir" `
    @hiddenArgs `
    @turbojpegArgs `
    --collect-submodules "win32com" `
    --collect-submodules "mss" `
    --collect-all "winpty" `
    --collect-all "dxcam" `
    --exclude-module "cv2" `
    --collect-all "comtypes" `
    --collect-all "pyaudiowpatch" `
    --hidden-import "_portaudiowpatch" `
    --collect-submodules "truesight_agent" `
    "$entryPoint"

# 5. Vérifie le résultat (onedir : dossier dist\truesight-agent\ + exe à l'intérieur).
$appDir  = Join-Path $scriptDir "dist\truesight-agent"
$exePath = Join-Path $appDir "truesight-agent.exe"
if (-not (Test-Path $exePath)) {
    Write-Host "=== Build échoué : exécutable introuvable ===" -ForegroundColor Red
    exit 1
}
Write-Host "=== Build réussi (onedir) ===" -ForegroundColor Green
Write-Host "Dossier applicatif : $appDir" -ForegroundColor Green
Write-Host "Exécutable : $exePath" -ForegroundColor Green

# 5bis. Signature Authenticode de l'exécutable — AVANT l'empaquetage, sinon le
#       zip (et son SHA-256) porteraient un binaire non signé.
if ($CertThumbprint -or $PfxPath) {
    $signScript = Join-Path $scriptDir "sign.ps1"
    $signParams = @{ Path = $exePath }
    if ($CertThumbprint) { $signParams["CertThumbprint"] = $CertThumbprint }
    if ($PfxPath)        { $signParams["PfxPath"] = $PfxPath }
    if ($PfxPassword)    { $signParams["PfxPassword"] = $PfxPassword }
    & $signScript @signParams
    if ($LASTEXITCODE -ne 0) {
        Write-Host "=== Build interrompu : signature échouée ===" -ForegroundColor Red
        exit 1
    }
} else {
    Write-Host "Binaire NON signé (« éditeur inconnu » à l'installation)." -ForegroundColor Yellow
    Write-Host "Pour signer : .\build.ps1 -CertThumbprint <empreinte>  (cf. SIGNING.md)" -ForegroundColor DarkGray
}

# 5ter. Programme de lecture des pointeuses (truesight-pointeuse.exe), SEPARE de
#       l'agent : sous licence GPL (pyzk), il est livre dans pointeuse\ avec ses
#       sources. Construit apres l'agent, signe de la meme facon, avant l'empaquetage.
Write-Host "Compilation du programme de lecture des pointeuses..." -ForegroundColor Yellow
# Jamais de reste d'un build precedent : un echec de PyInstaller ne doit pas
# laisser passer un ancien programme.
$pointeuseOld = Join-Path $scriptDir "dist\truesight-pointeuse"
if (Test-Path $pointeuseOld) { Remove-Item -Recurse -Force $pointeuseOld -Confirm:$false }
python -m PyInstaller `
    --onedir `
    --name "truesight-pointeuse" `
    --console `
    --noconfirm `
    --paths "$scriptDir" `
    --collect-submodules "zk" `
    "$scriptDir\run_pointeuse.py"
if ($LASTEXITCODE -ne 0) {
    Write-Host "=== Build echoue : PyInstaller (truesight-pointeuse) a echoue ===" -ForegroundColor Red
    exit 1
}

$pointeuseBuildDir = Join-Path $scriptDir "dist\truesight-pointeuse"
$pointeuseExe = Join-Path $pointeuseBuildDir "truesight-pointeuse.exe"
if (-not (Test-Path $pointeuseExe)) {
    Write-Host "=== Build echoue : truesight-pointeuse.exe introuvable ===" -ForegroundColor Red
    exit 1
}

if ($CertThumbprint -or $PfxPath) {
    $signParamsP = @{ Path = $pointeuseExe }
    if ($CertThumbprint) { $signParamsP["CertThumbprint"] = $CertThumbprint }
    if ($PfxPath)        { $signParamsP["PfxPath"] = $PfxPath }
    if ($PfxPassword)    { $signParamsP["PfxPassword"] = $PfxPassword }
    & (Join-Path $scriptDir "sign.ps1") @signParamsP
    if ($LASTEXITCODE -ne 0) {
        Write-Host "=== Build interrompu : signature de truesight-pointeuse.exe echouee ===" -ForegroundColor Red
        exit 1
    }
}

# Copie dans le paquet de l'agent : dist\truesight-agent\pointeuse\
$pointeuseDest = Join-Path $appDir "pointeuse"
if (Test-Path $pointeuseDest) { Remove-Item -Recurse -Force $pointeuseDest -Confirm:$false }
New-Item -ItemType Directory -Force -Path $pointeuseDest | Out-Null
Copy-Item -Path (Join-Path $pointeuseBuildDir "*") -Destination $pointeuseDest -Recurse -Force

# Sources (obligation GPL) : paquet du programme, run_pointeuse.py, pyzk tel
# qu'installe, texte de la licence.
$zkDir = "$(python -c "import zk, os; print(os.path.dirname(zk.__file__))")".Trim()
if ($LASTEXITCODE -ne 0 -or -not $zkDir -or -not (Test-Path (Join-Path $zkDir "__init__.py"))) {
    Write-Host "=== Build interrompu : package pyzk (zk) introuvable ===" -ForegroundColor Red
    exit 1
}
$srcStage = Join-Path $scriptDir "build\pointeuse-source"
if (Test-Path $srcStage) { Remove-Item -Recurse -Force $srcStage -Confirm:$false }
New-Item -ItemType Directory -Force -Path $srcStage | Out-Null
Copy-Item -Recurse -Force (Join-Path $scriptDir "truesight_pointeuse") (Join-Path $srcStage "truesight_pointeuse")
Copy-Item -Force (Join-Path $scriptDir "run_pointeuse.py") $srcStage
Copy-Item -Recurse -Force $zkDir (Join-Path $srcStage "zk")
Copy-Item -Force (Join-Path $scriptDir "truesight_pointeuse/COPYING") $srcStage
Get-ChildItem -Path $srcStage -Recurse -Directory -Filter "__pycache__" | Remove-Item -Recurse -Force -Confirm:$false
$srcZip = Join-Path $pointeuseDest "truesight-pointeuse-source.zip"
if (Test-Path $srcZip) { Remove-Item -Force $srcZip }
Compress-Archive -Path (Join-Path $srcStage "*") -DestinationPath $srcZip -CompressionLevel Optimal
if (-not (Test-Path $srcZip) -or (Get-Item $srcZip).Length -eq 0) {
    Write-Host "=== Build interrompu : zip des sources de la pointeuse non cree ===" -ForegroundColor Red
    exit 1
}
Write-Host "Programme pointeuse : $pointeuseDest" -ForegroundColor Green

# 6. Empaquetage : version.txt + zip versionné + empreinte SHA-256.
#    Le zip (contenant le dossier truesight-agent\) se téléverse tel quel dans le
#    dashboard (Réglages > Déploiement) → sert l'auto-update et le lien d'install.
Write-Host "Empaquetage du paquet de déploiement..." -ForegroundColor Yellow
$initFile = Join-Path $scriptDir "truesight_agent\__init__.py"
$verMatch = Select-String -Path $initFile -Pattern '__version__\s*=\s*"([^"]+)"'
$version = if ($verMatch) { $verMatch.Matches[0].Groups[1].Value } else { "0.0.0" }
# version.txt à la racine du dossier onedir : lu par le serveur au téléversement.
Set-Content -Path (Join-Path $appDir "version.txt") -Value $version -Encoding ASCII -NoNewline

$zipPath = Join-Path $scriptDir ("dist\truesight-agent-$version.zip")
if (Test-Path $zipPath) { Remove-Item -Force $zipPath }
Compress-Archive -Path $appDir -DestinationPath $zipPath -CompressionLevel Optimal
$sha = (Get-FileHash $zipPath -Algorithm SHA256).Hash.ToLower()
$sizeMb = [math]::Round((Get-Item $zipPath).Length / 1MB, 1)

Write-Host "=== Paquet prêt ===" -ForegroundColor Green
Write-Host "Version  : $version" -ForegroundColor Green
Write-Host "Paquet   : $zipPath ($sizeMb Mo)" -ForegroundColor Green
Write-Host "SHA-256  : $sha" -ForegroundColor Green
Write-Host "→ Téléverser ce .zip dans le dashboard : Réglages > Déploiement & mises à jour." -ForegroundColor Cyan
