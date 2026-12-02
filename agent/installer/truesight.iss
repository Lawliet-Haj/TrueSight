; ============================================================================
; TrueSight Agent - Installeur Windows (Inno Setup 6)
; ----------------------------------------------------------------------------
; Emballe le dossier onedir (dist\truesight-agent\) dans un seul setup.exe :
;   - installe dans C:\Program Files\TrueSight (droits hérités = Utilisateurs R+X,
;     requis pour relancer le helper/compagnon en session utilisateur) ;
;   - assistant : URL serveur + jeton d'enrôlement ;
;   - post-install : config.ini (ProgramData restreint) + service SYSTEM +
;     reprise sur échec + tâche compagnon + démarrage (postinstall.ps1) ;
;   - désinstalleur : arrête/supprime service + tâche (preuninstall.ps1).
;
; Mode SILENCIEUX (parc / GPO / Intune) :
;   setup.exe /VERYSILENT /SUPPRESSMSGBOXES /SERVERURL=https://srv1867777.hstgr.cloud /TOKEN=<jeton> [/VERIFYTLS=true]
;
; Compilation : build-installer.ps1 (passe /DAppVersion=<version>) ou
;   ISCC.exe /DAppVersion=1.0.0 installer\truesight.iss
; ============================================================================

#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif
; Jeton d'enrolement pre-embarque (optionnel), injecte a la COMPILATION via
; ISCC /DDefaultToken=<jeton>. Vide par defaut -> aucun secret dans le depot ;
; l'assistant demande alors le jeton normalement. Quand il est fourni, il pre-
; remplit le champ jeton et la page de saisie est sautee (install quasi sans clic).
#ifndef DefaultToken
  #define DefaultToken ""
#endif
; URL du serveur pre-remplie, injectee a la COMPILATION via
; ISCC /DDefaultServerUrl=https://mon-serveur. Evite de rebricoler ce fichier a
; chaque migration de serveur.
#ifndef DefaultServerUrl
  #define DefaultServerUrl "https://srv1867777.hstgr.cloud"
#endif

[Setup]
AppId={{A2F4C1E8-7B3D-4E9A-9C21-5D6F8B0A1E23}
AppName=TrueSight Agent
AppVersion={#AppVersion}
AppPublisher=Medicofi / Tire-Lait Express
AppPublisherURL={#DefaultServerUrl}
DefaultDirName={autopf}\TrueSight
DisableProgramGroupPage=yes
DisableDirPage=yes
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\dist
OutputBaseFilename=TrueSightAgent-Setup-{#AppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayName=TrueSight Agent {#AppVersion}
UninstallDisplayIcon={app}\truesight-agent.exe
VersionInfoVersion={#AppVersion}
VersionInfoCompany=Medicofi / Tire-Lait Express
VersionInfoDescription=Agent de supervision TrueSight

[Languages]
Name: "french"; MessagesFile: "compiler:Languages\French.isl"

[Files]
; Dossier onedir complet (exe + _internal\ + companion.vbs généré au runtime).
Source: "..\dist\truesight-agent\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion
; Scripts de cycle de vie (configuration système au post-install / désinstall).
Source: "postinstall.ps1"; DestDir: "{app}"; Flags: ignoreversion
Source: "preuninstall.ps1"; DestDir: "{app}"; Flags: ignoreversion

[Run]
; Post-installation : configuration + service + compagnon + démarrage.
; La ligne de commande est construite par GetRunParams (omet -Token s'il est vide :
; passer -Token "" à powershell -File casse l'analyse des arguments → exit 1).
Filename: "powershell.exe"; \
  Parameters: "{code:GetRunParams}"; \
  StatusMsg: "Configuration du service TrueSight..."; \
  Flags: runhidden waituntilterminated

[UninstallRun]
; Arrêt/suppression du service + tâche avant le retrait des fichiers.
Filename: "powershell.exe"; \
  Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\preuninstall.ps1"""; \
  RunOnceId: "RemoveTrueSightAgent"; \
  Flags: runhidden waituntilterminated

[Code]
var
  ServerPage: TInputQueryWizardPage;

procedure InitializeWizard;
begin
  { Page de saisie : URL serveur + jeton. Pré-remplie depuis les paramètres de
    ligne de commande (/SERVERURL= /TOKEN=) — ce qui rend le mode silencieux
    fonctionnel sans afficher la page. }
  ServerPage := CreateInputQueryPage(wpWelcome,
    'Configuration de l''agent',
    'Connexion au serveur TrueSight',
    'Renseignez l''URL du serveur et le jeton d''enrôlement fournis par l''administrateur.');
  ServerPage.Add('URL du serveur (https://...)', False);
  ServerPage.Add('Jeton d''enrôlement', False);
  ServerPage.Values[0] := ExpandConstant('{param:SERVERURL|{#DefaultServerUrl}}');
  ServerPage.Values[1] := ExpandConstant('{param:TOKEN|{#DefaultToken}}');
end;

{ Saute la page de saisie quand l'URL ET le jeton sont deja renseignes (jeton
  embarque a la compilation, ou passe en /SERVERURL= /TOKEN=) -> le double-clic
  enchaine directement sur l'installation, sans rien a saisir. }
function ShouldSkipPage(PageID: Integer): Boolean;
begin
  Result := False;
  if PageID = ServerPage.ID then
    Result := (Trim(ServerPage.Values[0]) <> '') and (Trim(ServerPage.Values[1]) <> '');
end;

function GetServerUrl(Param: String): String;
begin
  Result := Trim(ServerPage.Values[0]);
end;

function GetToken(Param: String): String;
begin
  Result := Trim(ServerPage.Values[1]);
end;

function GetVerifyTls(Param: String): String;
begin
  Result := ExpandConstant('{param:VERIFYTLS|true}');
end;

{ Construit la ligne de commande de postinstall.ps1. On OMET -Token quand il est
  vide : un argument vide "" passé à « powershell -File » casse l'analyse des
  arguments (décalage des paramètres → exit 1, le script ne démarre pas). }
function GetRunParams(Param: String): String;
var
  p: String;
begin
  p := '-NoProfile -ExecutionPolicy Bypass -File "' + ExpandConstant('{app}') + '\postinstall.ps1"';
  p := p + ' -AppDir "' + ExpandConstant('{app}') + '"';
  p := p + ' -ServerUrl "' + GetServerUrl('') + '"';
  p := p + ' -VerifyTls "' + GetVerifyTls('') + '"';
  if Trim(GetToken('')) <> '' then
    p := p + ' -Token "' + GetToken('') + '"';
  if Trim(ExpandConstant('{param:SITE|}')) <> '' then
    p := p + ' -Site "' + ExpandConstant('{param:SITE|}') + '"';
  Result := p;
end;

function NextButtonClick(CurPageID: Integer): Boolean;
begin
  Result := True;
  if CurPageID = ServerPage.ID then
  begin
    if Trim(ServerPage.Values[0]) = '' then
    begin
      MsgBox('Veuillez indiquer l''URL du serveur.', mbError, MB_OK);
      Result := False;
    end
    { Le jeton n'est exigé que sur une machine VIERGE : si un config.ini existe
      déjà (réinstallation / mise à jour), on peut laisser le jeton vide et
      conserver la configuration en place. }
    else if (Trim(ServerPage.Values[1]) = '') and
            (not FileExists(ExpandConstant('{commonappdata}\TrueSight\config.ini'))) then
    begin
      MsgBox('Veuillez indiquer le jeton d''enrôlement (Réglages > Déploiement sur le dashboard),'
        + #13#10 + 'ou laissez vide si l''agent est déjà configuré sur ce poste.', mbError, MB_OK);
      Result := False;
    end;
  end;
end;

procedure StopExistingAgent();
var
  rc: Integer;
  ps: String;
begin
  { Libère les fichiers de l'onedir AVANT la copie. Étapes (ordre important) :
    1. DÉSACTIVE le service (start= disabled) : sinon l'action de reprise sur échec
       (sc failure … restart) le RELANCE en plein milieu de l'install quand on tue
       ses process → un nouveau process verrouille _internal\*.pyd → rollback.
    2. Arrête le service et ATTEND l'arrêt effectif.
    3. Arrête la tâche compagnon + tue les helpers résiduels (session utilisateur)
       et le programme de lecture des pointeuses (truesight-pointeuse), qui
       survivent à l'arrêt du service et verrouillent les .pyd.
    4. ATTEND qu'il n'en reste aucun (handles libérés).
    Le postinstall repasse ensuite le service en start= auto + reprise sur échec. }
  ps := 'sc.exe config TrueSightAgent start= disabled | Out-Null;'
      + ' Stop-Service TrueSightAgent -Force -ErrorAction SilentlyContinue;'
      + ' for ($i=0; $i -lt 40; $i++) { $s=Get-Service TrueSightAgent -ErrorAction SilentlyContinue; if (-not $s -or $s.Status -eq ''Stopped'') { break }; Start-Sleep -Milliseconds 500 };'
      + ' try { Stop-ScheduledTask -TaskName ''TrueSight Companion'' -ErrorAction SilentlyContinue } catch {};'
      + ' Get-Process truesight-agent -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue;'
      + ' Get-Process truesight-pointeuse -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue;'
      + ' for ($i=0; $i -lt 40; $i++) { if (-not (Get-Process truesight-agent,truesight-pointeuse -ErrorAction SilentlyContinue)) { break }; Start-Sleep -Milliseconds 500 };'
      + ' Start-Sleep -Seconds 2';
  Exec('powershell.exe', '-NoProfile -ExecutionPolicy Bypass -Command "' + ps + '"', '', SW_HIDE, ewWaitUntilTerminated, rc);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  StopExistingAgent();
  Result := '';
end;
