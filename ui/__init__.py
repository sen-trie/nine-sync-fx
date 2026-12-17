from .operators.accessories import (
    NINESYNC_FX_OT_clean,
    NINESYNC_FX_OT_copy_report,
    NINESYNC_FX_OT_import_accessory,
    NINESYNC_FX_OT_key_accessory_visibility,
    NINESYNC_FX_OT_select_object,
)
from .operators.bake import NINESYNC_FX_OT_bake_effects
from .operators.controls import NINESYNC_FX_OT_assign_control
from .operators.effects import (
    NINESYNC_FX_OT_clear_precull,
    NINESYNC_FX_OT_refresh_effects,
    NINESYNC_FX_OT_reset_params,
)
from .operators.library import (
    NineSyncCompositorChoice,
    NINESYNC_FX_OT_add_compositors,
    NINESYNC_FX_OT_open_core_library,
    NINESYNC_FX_OT_rebuild_core_library,
)
from .operators.apply_effect import (
    NINESYNC_FX_OT_apply_effect,
    NINESYNC_FX_OT_cancel_material_confirmation,
    NINESYNC_FX_OT_remove_effect,
    NINESYNC_FX_OT_retarget_fx_controller,
)
from .operators.model_effect_setup import SETUP_CLASSES
from .panels.accessories import NINESYNC_FX_PT_accessories
from .panels.accessory_effects import NINESYNC_FX_PT_effects
from .panels.bake import NINESYNC_FX_PT_bake
from .panels.main import NINESYNC_FX_PT_main
from .panels.fx_materials import (
    NineSyncMMEGlobalPass,
    NineSyncMMEParameter,
    NineSyncMMERemovalSlot,
    NINESYNC_FX_OT_rebuild_fx_material,
    NINESYNC_FX_OT_remove_material_effect,
    NINESYNC_FX_OT_select_material_slot,
    NINESYNC_FX_PT_fx_materials,
    NINESYNC_FX_PT_fx_pass,
)
from .panels.selected import NINESYNC_FX_OT_dismiss_skipped_pass_notice, NINESYNC_FX_PT_selected
from .panels.settings import NINESYNC_FX_PT_settings
from .preferences import NineSyncFXPreferences
from .properties import (
    NineSyncFXAccessory,
    NineSyncFXLink,
    NineSyncFXSettings,
)



CLASSES = (
    *SETUP_CLASSES,
    NineSyncCompositorChoice,
    NINESYNC_FX_OT_add_compositors,
    NineSyncMMEParameter,
    NineSyncMMEGlobalPass,
    NineSyncMMERemovalSlot,
    NineSyncFXPreferences,
    NineSyncFXLink,
    NineSyncFXAccessory,
    NineSyncFXSettings,
    NINESYNC_FX_OT_refresh_effects,
    NINESYNC_FX_OT_key_accessory_visibility,
    NINESYNC_FX_OT_import_accessory,
    NINESYNC_FX_OT_clear_precull,
    NINESYNC_FX_OT_bake_effects,
    NINESYNC_FX_OT_reset_params,
    NINESYNC_FX_OT_select_object,
    NINESYNC_FX_OT_rebuild_core_library,
    NINESYNC_FX_OT_open_core_library,
    NINESYNC_FX_OT_assign_control,
    NINESYNC_FX_OT_apply_effect,
    NINESYNC_FX_OT_cancel_material_confirmation,
    NINESYNC_FX_OT_remove_effect,
    NINESYNC_FX_OT_remove_material_effect,
    NINESYNC_FX_OT_retarget_fx_controller,
    NINESYNC_FX_OT_rebuild_fx_material,
    NINESYNC_FX_OT_dismiss_skipped_pass_notice,
    NINESYNC_FX_OT_select_material_slot,
    NINESYNC_FX_OT_clean,
    NINESYNC_FX_OT_copy_report,
    NINESYNC_FX_PT_accessories,
    NINESYNC_FX_PT_main,
    NINESYNC_FX_PT_fx_materials,
    NINESYNC_FX_PT_fx_pass,
    NINESYNC_FX_PT_selected,
    NINESYNC_FX_PT_settings,
    NINESYNC_FX_PT_bake,
    NINESYNC_FX_PT_effects,
)
