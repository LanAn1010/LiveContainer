//
//  LCBundledSideStoreTranslator.swift
//  LiveContainerSwiftUI
//
//  TrollStore 单独版不要 SideStoreTranslator 插件：
//  启动时清理旧版部署的 SideStoreTranslator 文件夹。
//

import Foundation

enum LCBundledSideStoreTranslator {
    static func sync() {
        let fm = FileManager.default
        for root in [LCPath.tweakPath, LCPath.lcGroupTweakPath] {
            try? fm.removeItem(at: root.appendingPathComponent("SideStoreTranslator"))
        }
        UserDefaults.standard.removeObject(forKey: "LCSideStoreTranslatorSignedDigest")
    }
}
