{ config, lib, pkgs, ... }:
let
  cfg = config.sona.codexAccess;
  package = pkgs.callPackage ./package.nix { inherit (cfg) codex; };
in {
  options.sona.codexAccess = {
    enable = lib.mkEnableOption "Sona accessibility shortcuts in the Codex terminal";
    # The Codex that these shortcuts are put in front of. Sona has one of its
    # own, newer than NixOS's.
    codex = lib.mkPackageOption pkgs "codex" { };
  };

  config = lib.mkIf cfg.enable {
    environment.systemPackages = [ (lib.hiPrio package) ];
    environment.etc."codex/skills/sona-codex-access/SKILL.md".source =
      "${package}/share/sona-codex/skills/sona-codex-access/SKILL.md";
  };
}
