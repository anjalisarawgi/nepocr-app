from django.urls import path 
from . import views


urlpatterns =[
    path('', views.upload_image, name = 'main_page'),
    path('login/', views.login_view, name = 'login'),
    path('logout/', views.logout_view, name = 'logout'),
    path('delete/<int:pk>/', views.delete_image, name='delete_image'),
    path('crop/<int:pk>/', views.crop_image, name='crop_image'),
    path('reset/<int:pk>/', views.reset_image, name='reset_image'),
    path('image/<int:pk>/', views.upload_image, name='view_image'),
    path('advance/<int:pk>/', views.advance_to_preprocessing, name='advance_to_preprocessing'),
    # path('gaussian/<int:pk>/', views.apply_gaussian, name='apply_gaussian'),
    path('preprocess/<int:pk>/', views.apply_preprocessing, name='apply_preprocessing'),
    path('advance-segmentation/<int:pk>/', views.advance_to_segmentation, name='advance_to_segmentation'),
    path('segment/<int:pk>/', views.run_segmentation, name='run_segmentation'),
    path('save-segmentation/<int:pk>/', views.save_segmentation, name='save_segmentation'),
    path('add-baseline/<int:pk>/', views.add_baseline_polygon, name='add_baseline_polygon'),
    path('back-to-preprocessing/<int:pk>/', views.back_to_preprocessing, name='back_to_preprocessing'),
    path('advance-ocr/<int:pk>/', views.advance_to_ocr, name='advance_to_ocr'),
    path('back-to-segmentation/<int:pk>/', views.back_to_segmentation, name='back_to_segmentation'),
    path('run-ocr/<int:pk>/', views.run_ocr, name='run_ocr'),
    path('download-ocr-text/<int:pk>/', views.download_ocr_text, name='download_ocr_text'),
    path('edit-ocr/<int:pk>/', views.edit_ocr, name='edit_ocr'),
    path('summarize/<int:pk>/', views.summarize_transcription, name='summarize_transcription'),
    path('explain/<int:pk>/', views.explain_transcription, name='explain_transcription'),
    path('batch/create/', views.create_batch, name='create_batch'),
    path('batch/<int:batch_id>/step/<int:doc_id>/', views.batch_step, name='batch_step'),
    path('run-ocr-step/<int:pk>/', views.run_ocr_step, name='run_ocr_step'),
    path('batch/<int:batch_id>/delete/', views.delete_batch, name='delete_batch'),
    path('api-keys/', views.save_api_keys, name='save_api_keys'),
    path('api-keys/delete/', views.delete_api_key, name='delete_api_key'),
]   
