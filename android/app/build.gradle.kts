plugins {
    id("com.android.application") version "8.13.2"
    id("org.jetbrains.kotlin.android") version "2.3.10"
}

android {
    namespace = "bot.avibe.android"
    compileSdk = 36

    defaultConfig {
        applicationId = "bot.avibe.android"
        // Development build floor. Support is determined separately by the device matrix.
        minSdk = 26
        targetSdk = 36
        versionCode = 4
        versionName = "0.1.3"
        buildConfigField("boolean", "LOCAL_FIXTURE", "false")
        // Iroh supports the four Android ABIs below; JNA's legacy ABIs are not usable by it.
        ndk.abiFilters.addAll(listOf("armeabi-v7a", "arm64-v8a", "x86", "x86_64"))
    }

    buildTypes {
        debug {
            applicationIdSuffix = ".debug"
        }
        create("fixture") {
            initWith(getByName("debug"))
            applicationIdSuffix = ".fixture"
            buildConfigField("boolean", "LOCAL_FIXTURE", "true")
        }
        create("irohProbe") {
            initWith(getByName("debug"))
            applicationIdSuffix = ".irohprobe"
        }
    }

    buildFeatures.buildConfig = true
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

kotlin.compilerOptions.jvmTarget.set(org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17)

dependencies {
    implementation("com.google.android.gms:play-services-cloud-messaging:17.2.0")
    implementation("com.google.firebase:firebase-messaging:24.1.2") {
        exclude(group = "com.google.firebase", module = "firebase-measurement-connector")
    }
    // Already part of messaging; named here to delete the installation ID together with the token.
    implementation("com.google.firebase:firebase-installations:17.2.0")
    // HttpURLConnection cannot send the relay's provider PATCH.
    implementation("com.squareup.okhttp3:okhttp:4.12.0")
    implementation("androidx.webkit:webkit:1.12.1")
    implementation("computer.iroh:iroh-android:1.2.0")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-core:1.9.0")
    testImplementation("org.json:json:20240303")
    testImplementation("junit:junit:4.13.2")
}

androidComponents.onVariants { variant ->
    // The transitive JVM jar also carries desktop builds of libiroh_ffi.
    variant.packaging.resources.excludes.addAll("darwin-*/**", "linux-*/**", "win32-*/**")
}

// Filter only the direct-download APK. The bundle shares the release variant.
val stageArmLibraries = tasks.register<Sync>("stageReleaseApkArmLibraries") {
    from(tasks.named("stripReleaseDebugSymbols"))
    include("lib/arm64-v8a/**", "lib/armeabi-v7a/**")
    into(layout.buildDirectory.dir("releaseApkArmLibraries"))
}
android.applicationVariants.all {
    if (name == "release") {
        packageApplicationProvider.configure {
            jniFolders.setFrom(stageArmLibraries)
        }
    }
}

val mobileUiDir = rootProject.file("../ui")
val mobileAssets = layout.buildDirectory.dir("generated/mobileOnboarding/assets")
val appLicensesScript = rootProject.file("scripts/generate_app_licenses.py")
val appLicensesHelpers = rootProject.file("../ios/scripts/app_licenses.py")
val appLicenseSources = rootProject.files(
    fileTree(rootProject.file("licenses")),
    rootProject.file("../packaging/iroh-apple/license-sources.json"),
    rootProject.file("../scripts/cargo_notices.py"),
)
val buildMobileOnboarding by tasks.registering(Exec::class) {
    workingDir(mobileUiDir)
    commandLine("npm", "run", "build:mobile", "--", "--mode", "android")
    inputs.files(fileTree(mobileUiDir) { exclude("node_modules/**", "dist/**", "*.tsbuildinfo") })
    inputs.files(appLicensesScript, appLicensesHelpers, appLicenseSources)
    outputs.dir(mobileAssets)
    doLast {
        providers.exec {
            commandLine("python3", appLicensesScript, "--bundle", mobileAssets.get().dir("mobile").asFile)
        }.result.get().assertNormalExitValue()
    }
}
android.sourceSets["main"].assets.srcDir(mobileAssets)
tasks.named("preBuild") { dependsOn(buildMobileOnboarding) }

// The public Firebase client is registered only for bot.avibe.android. No debug or fixture
// variant may talk to that project. Read the client explicitly after opt-in, not at startup.
abstract class StageReleasePushConfig : DefaultTask() {
    @get:InputFile abstract val config: RegularFileProperty
    @get:OutputDirectory abstract val directory: DirectoryProperty

    @TaskAction fun stage() {
        config.get().asFile.copyTo(directory.file("google-services.json").get().asFile, overwrite = true)
    }
}

androidComponents.onVariants(androidComponents.selector().withBuildType("release")) { variant ->
    val stage = tasks.register<StageReleasePushConfig>("stageReleasePushConfig") {
        config.set(layout.projectDirectory.file("google-services.json"))
    }
    variant.sources.assets?.addGeneratedSourceDirectory(stage, StageReleasePushConfig::directory)
}
