#nullable enable
using System;
using System.IO;
using System.Linq;
using UnityEditor;
using UnityEditor.Build.Reporting;

public static class DarwinlessExport
{
    public static void Export()
    {
        var output = Environment.GetEnvironmentVariable("DARWINLESS_EXPORT_PATH");
        if (string.IsNullOrWhiteSpace(output))
            throw new ArgumentException("Set DARWINLESS_EXPORT_PATH to the export destination.");

        var scenes = EditorBuildSettings
            .scenes.Where(scene => scene.enabled)
            .Select(scene => scene.path)
            .ToArray();
        if (scenes.Length == 0)
            throw new InvalidOperationException("Enable at least one scene in the build settings.");
        if (PlayerSettings.iOS.sdkVersion != iOSSdkVersion.DeviceSDK)
            throw new InvalidOperationException("Set the iOS SDK to Device SDK.");

        var path = Path.GetFullPath(output);
        var options = BuildOptions.StrictMode;
        if (Environment.GetEnvironmentVariable("DARWINLESS_EXPORT_APPEND") == "1")
        {
            if (BuildPipeline.BuildCanBeAppended(BuildTarget.iOS, path) != CanAppendBuild.Yes)
                throw new InvalidOperationException(
                    "Unity cannot append to the existing Xcode export. Choose a new destination."
                );
            options |= BuildOptions.AcceptExternalModificationsToPlayer;
        }

        var report = BuildPipeline.BuildPlayer(scenes, path, BuildTarget.iOS, options);
        if (report.summary.result != BuildResult.Succeeded)
            throw new InvalidOperationException(
                $"iOS export failed with result {report.summary.result}."
            );
    }
}
