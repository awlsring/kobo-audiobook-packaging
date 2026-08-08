{
  description = "Kobo MP3 Packaging";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
  };

  outputs = {
    self,
    nixpkgs,
  }: let
    allSystems = [
      "x86_64-linux"
      "aarch64-linux"
      "x86_64-darwin"
      "aarch64-darwin"
    ];

    forAllSystems = f:
      nixpkgs.lib.genAttrs allSystems (system:
        f {
          pkgs = import nixpkgs {
            inherit system;
          };
          inherit system;
        });
  in {
    devShells = forAllSystems ({pkgs, ...}: {
      default = pkgs.mkShell {
        packages = with pkgs; [
          direnv

          # The whole job: ffprobe reads chapter metadata, ffmpeg cuts and
          # transcodes. The default build carries both and is free-licensed,
          # unlike ffmpeg-full.
          ffmpeg

          # kobo_audiobook.py is stdlib-only, so a bare interpreter is enough.
          python3

          # For eyeballing a built .mp3z without renaming it back to .zip.
          unzip
        ];
      };
    });
  };
}
