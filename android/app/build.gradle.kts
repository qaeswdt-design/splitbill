plugins {
    id("com.android.application")
    id("com.chaquo.python")
}

android {
    namespace = "io.github.qaeswdt.splitbill"
    compileSdk = 35

    defaultConfig {
        // v0.1.1 以前的 App 用的是每次建置都不同的臨時金鑰，新版沒辦法直接覆蓋安裝，
        // 所以從 v0.2.0 起換一個 App ID：可以跟舊版同時裝著，先把帳本匯入、對過帳再刪舊版。
        applicationId = "io.github.qaeswdt.splitbill2"
        minSdk = 26
        targetSdk = 35
        versionCode = (System.getenv("VERSION_CODE") ?: "1").toInt()
        versionName = System.getenv("VERSION_NAME") ?: "0.1.0"
        ndk {
            // 一般手機是 arm64-v8a；x86_64 給電腦上的模擬器用
            abiFilters += listOf("arm64-v8a", "x86_64")
        }
    }

    // 有設定簽章金鑰（GitHub Secrets）就用它簽，之後更新 App 才能直接覆蓋安裝、不用刪掉重裝；
    // 沒設定就用 Android 預設的 debug 金鑰。
    val ksFile = System.getenv("SPLITBILL_KEYSTORE")
    signingConfigs {
        if (ksFile != null && file(ksFile).exists()) {
            create("splitbill") {
                storeFile = file(ksFile)
                storePassword = System.getenv("SPLITBILL_KEYSTORE_PASSWORD")
                keyAlias = System.getenv("SPLITBILL_KEY_ALIAS")
                keyPassword = System.getenv("SPLITBILL_KEY_PASSWORD")
            }
        }
    }
    buildTypes {
        getByName("release") {
            isMinifyEnabled = false
            signingConfig = signingConfigs.findByName("splitbill") ?: signingConfigs.getByName("debug")
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

// 直接使用專案根目錄的 splitbill 套件（跟電腦版同一份程式碼），建置時複製進來
val pySrc = layout.buildDirectory.dir("generated/splitbill-python").get().asFile
copy {
    from("../../splitbill")
    into(File(pySrc, "splitbill"))
    exclude("**/__pycache__/**", "**/*.pyc")
}

chaquopy {
    defaultConfig {
        version = "3.13"
    }
    sourceSets {
        getByName("main") {
            srcDir(pySrc)
        }
    }
}
